# Copyright (C) 2026 Open Source Robotics Foundation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""
Decide whether a change needs to be built and tested.

Usage:
        gzdev filter-build-and-test
                [--build-platform=(none|gh-actions|jenkins)]
                [--build-system=(cmake|bazel)]
                [--return-if-none=N]
                [--base=REF] [--head=REF]
                [--repo-path=DIR]
                [--junit-output=FILE]

For now the answer is either "no build needed" or "build and run all tests":
a change needs neither a build nor tests when every file it touches matches the
patterns in plugins/config/filter-build-and-test.patterns.

Exit codes:
        0       the tool ran fine and found a file that needs a build and
                tests, no changed files, a CI run that is not a pull request,
                or no --return-if-none
        N       the tool ran fine, the change needs neither (--return-if-none)
        1       the tool could not decide (git, event file, pattern file)
        2       bad arguments

Logs go to stderr. stdout is kept for the machine-readable result of later
versions and stays empty for now.

This module uses only the Python standard library so it can run on machines
without gzdev's requirements installed.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from xml.sax.saxutils import escape, quoteattr

PLATFORMS = ('none', 'gh-actions', 'jenkins')
BUILD_SYSTEMS = ('cmake', 'bazel')
KNOWN_SECTIONS = (('common',)
                  + tuple('build-system:' + s for s in BUILD_SYSTEMS)
                  + tuple('build-platform:' + p for p in PLATFORMS))
DEFAULT_PATTERNS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'config', 'filter-build-and-test.patterns')
GH_PR_EVENTS = ('pull_request', 'pull_request_target')
SHA_RE = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')
EXIT_OK = 0
EXIT_FAILURE = 1
MIN_RETURN_IF_NONE = 3
MAX_RETURN_IF_NONE = 125
MAX_LISTED_FILES = 20
# Control characters, escaped wherever a file name is reported
CONTROL_RE = re.compile('[\x00-\x1f\x7f-\x9f]')


class FilterBuildAndTestError(Exception):
    """The tool cannot decide; main() turns it into exit code 1."""


# --- patterns --------------------------------------------------------------

def compile_pattern(text, where):
    try:
        pattern = re.compile(text)
    except (re.error, OverflowError) as ex:
        # OverflowError: a repeat count such as a{4294967296}
        raise FilterBuildAndTestError('%s: invalid regular expression %r: %s'
                                      % (where, text, ex))
    # A pattern that matches an empty string, such as one with a stray '|',
    # matches almost every path
    if pattern.search(''):
        raise FilterBuildAndTestError('%s: %r matches an empty string'
                                      % (where, text))
    return pattern


def load_patterns(path):
    """Return {section name: [compiled patterns]} read from a pattern file."""
    try:
        with open(path, encoding='utf-8-sig') as patterns_file:
            lines = patterns_file.read().splitlines()
    except (OSError, UnicodeDecodeError) as ex:
        raise FilterBuildAndTestError('cannot read %s: %s' % (path, ex))
    sections = {}
    current = None
    for number, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        where = '%s:%d' % (path, number)
        if line.startswith('['):
            # Every line starting with '[' is a section header: a mistyped
            # one must not become a character class that matches most paths
            current = line[1:-1]
            if not line.endswith(']') or current not in KNOWN_SECTIONS:
                raise FilterBuildAndTestError('%s: unknown section %s'
                                              % (where, line))
            sections.setdefault(current, [])
        elif current is None:
            raise FilterBuildAndTestError('%s: pattern outside any section'
                                          % where)
        else:
            sections[current].append(compile_pattern(line, where))
    return sections


def active_sections(build_platform, build_system):
    return ['common', 'build-system:' + build_system,
            'build-platform:' + build_platform]


def active_patterns(sections, build_platform, build_system):
    return [pattern for name in active_sections(build_platform, build_system)
            for pattern in sections.get(name, [])]


def is_ignorable(path, patterns):
    return any(pattern.search(path) for pattern in patterns)


# --- change set ------------------------------------------------------------

def git(repo_path, *args):
    """Run git in repo_path and return its stdout."""
    cmd = ['git', '-C', repo_path] + list(args)
    try:
        result = subprocess.run(cmd, capture_output=True)
    except OSError as ex:
        raise FilterBuildAndTestError('cannot run git: %s' % ex)
    if result.returncode != 0:
        message = "'%s' failed with exit code %d" % (' '.join(cmd),
                                                     result.returncode)
        stderr = result.stderr.decode('utf-8', 'replace').strip()
        if stderr:
            message += ': ' + stderr
        raise FilterBuildAndTestError(message)
    return result.stdout.decode('utf-8', 'surrogateescape')


def split_nul(output):
    return [path for path in output.split('\0') if path]


def diff_paths(repo_path, *revisions):
    """Paths changed between revisions; one revision means the working tree."""
    # Paths from the top even with diff.relative, submodule bumps even when
    # the config ignores them, and '--' so a revision named like a file is not
    # ambiguous
    return split_nul(git(repo_path, '-c', 'diff.relative=false', 'diff',
                         '--name-only', '--no-renames',
                         '--ignore-submodules=none', '-z', *revisions, '--'))


def merge_base(repo_path, first, second):
    try:
        base = git(repo_path, 'merge-base', first, second).strip()
    except FilterBuildAndTestError as ex:
        reason = str(ex)
        # merge-base fails without a message when the commits share no
        # history, which is what a clone too shallow to reach it looks like.
        # Any failure in a shallow clone gets the hint, after git's message.
        shallow = git(repo_path, 'rev-parse', '--is-shallow-repository')
        if shallow.strip() == 'true':
            reason += '; the clone is shallow, fetch more history'
        raise FilterBuildAndTestError(
            'cannot find the merge base of %s and %s: %s'
            % (first, second, reason))
    log('merge base of %s and %s: %s' % (first, second, base))
    return base


def commit_exists(repo_path, sha):
    result = subprocess.run(
        ['git', '-C', repo_path, 'cat-file', '-e', sha + '^{commit}'],
        capture_output=True)
    return result.returncode == 0


def check_sha(value, origin):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise FilterBuildAndTestError('%s is not a commit SHA: %r'
                                      % (origin, value))
    return value


def working_tree_changes(repo_path, base):
    """Changes since the merge-base, uncommitted and untracked included."""
    paths = diff_paths(repo_path, merge_base(repo_path, base, 'HEAD'))
    untracked = split_nul(git(repo_path, 'ls-files', '--others',
                              '--exclude-standard', '-z'))
    # git rm --cached lists a path both as deleted and as untracked
    return list(dict.fromkeys(paths + untracked))


def explicit_changes(repo_path, base, head):
    # From a subdirectory, ls-files --others (and diff with diff.relative)
    # would list paths relative to it and miss the files outside it
    top = git(repo_path, 'rev-parse', '--show-toplevel').rstrip('\n')
    if head:
        return diff_paths(top, merge_base(top, base, head), head)
    return working_tree_changes(top, base)


def jenkins_changes(repo_path, env):
    """Changes of a ghprb pull request, or None outside a pull request."""
    target = env.get('ghprbTargetBranch', '')
    commit = env.get('ghprbActualCommit', '')
    if not target or not commit:
        return None
    commit = check_sha(commit, 'ghprbActualCommit')
    base = merge_base(repo_path, 'origin/' + target, commit)
    return diff_paths(repo_path, base, commit)


def read_event_base_sha(event_path):
    if not event_path:
        raise FilterBuildAndTestError('GITHUB_EVENT_PATH is not set')
    try:
        with open(event_path, encoding='utf-8') as event_file:
            sha = json.load(event_file)['pull_request']['base']['sha']
    except (OSError, ValueError, KeyError, TypeError) as ex:
        raise FilterBuildAndTestError(
            'cannot read pull_request.base.sha from %s: %r' % (event_path, ex))
    return check_sha(sha, 'pull_request.base.sha')


def gh_actions_changes(repo_path, env):
    """Changes of a GitHub pull request, or None outside a pull request.

    HEAD must be the test-merge commit (base + PR). On pull_request that is
    what actions/checkout fetches, alone, so fetch the base commit alone and
    compare the two trees; no history is needed. On pull_request_target it
    checks out the base branch: no changes, so the build runs.
    """
    if env.get('GITHUB_EVENT_NAME', '') not in GH_PR_EVENTS:
        return None
    base = read_event_base_sha(env.get('GITHUB_EVENT_PATH', ''))
    if not commit_exists(repo_path, base):
        git(repo_path, 'fetch', '--no-tags', '--depth=1', 'origin', base)
    return diff_paths(repo_path, base, 'HEAD')


def changed_files(args, env):
    """Changed paths, or None when the CI context is not a pull request."""
    if args.base:
        head = args.head
        if not head and args.build_platform != 'none':
            head = 'HEAD'  # only a local run counts uncommitted files
        return explicit_changes(args.repo_path, args.base, head)
    if args.build_platform == 'jenkins':
        return jenkins_changes(args.repo_path, env)
    return gh_actions_changes(args.repo_path, env)


# --- reporting -------------------------------------------------------------

def printable(text):
    """Escape control characters, so the text stays on one line."""
    return CONTROL_RE.sub(lambda match: '\\x%02x' % ord(match.group()), text)


def log(message):
    # A file name with a newline must not start a line of its own, such as a
    # GitHub workflow command
    print('filter-build-and-test: ' + printable(message), file=sys.stderr)


def no_build_message(changed):
    return ('No build or tests needed: all %d changed files match the ignore'
            ' patterns' % len(changed))


def write_junit(path, changed):
    """Write a JUnit report with one skipped test case explaining the skip."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    message = no_build_message(changed)
    details = '\n'.join(printable(name) for name in changed)
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testsuite name="filter-build-and-test" tests="1" failures="0"'
        ' errors="0" skipped="1">\n'
        '  <testcase classname="filter-build-and-test"'
        ' name="no_build_needed">\n'
        '    <skipped message=%s>%s</skipped>\n'
        '  </testcase>\n'
        '</testsuite>\n') % (quoteattr(message), escape(details))
    with open(path, 'w', encoding='utf-8',
              errors='backslashreplace') as junit_file:
        junit_file.write(content)


def report_gh_actions(changed, env):
    """Add a section to the job summary and annotate the run."""
    message = no_build_message(changed)
    summary_path = env.get('GITHUB_STEP_SUMMARY', '')
    if summary_path:
        lines = ['### CI skipped', '', message + ':', '']
        lines += ['- `%s`' % printable(path) for path in changed]
        with open(summary_path, 'a', encoding='utf-8',
                  errors='backslashreplace') as summary_file:
            summary_file.write('\n'.join(lines) + '\n')
    # Last: a summary that cannot be written leaves no "CI skipped" notice on
    # a run that builds. Workflow commands must start at the beginning of the
    # line
    print('::notice title=CI skipped::' + message, file=sys.stderr)


def log_paths(title, paths):
    log(title)
    for path in paths[:MAX_LISTED_FILES]:
        log('  ' + path)
    if len(paths) > MAX_LISTED_FILES:
        log('  ... and %d more' % (len(paths) - MAX_LISTED_FILES))


# --- decision --------------------------------------------------------------

def decide(args, env, patterns_file):
    """Return the exit code for a parsed command line."""
    patterns = active_patterns(load_patterns(patterns_file),
                               args.build_platform, args.build_system)
    changed = changed_files(args, env)
    if changed is None:
        log('not a pull request: build and run all tests')
        return EXIT_OK
    if not changed:
        log('found no changed files: build and run all tests')
        return EXIT_OK
    needs_build = [path for path in changed
                   if not is_ignorable(path, patterns)]
    if needs_build:
        log_paths('%d of %d changed files need a build and tests:'
                  % (len(needs_build), len(changed)), needs_build)
        return EXIT_OK
    log_paths(no_build_message(changed) + ':', changed)
    if args.junit_output:
        write_junit(args.junit_output, changed)
    if args.build_platform == 'gh-actions':
        report_gh_actions(changed, env)
    if args.return_if_none is None:
        return EXIT_OK
    return args.return_if_none


# --- command line ----------------------------------------------------------

def return_code(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError('%r is not an integer' % text)
    if not MIN_RETURN_IF_NONE <= value <= MAX_RETURN_IF_NONE:
        raise argparse.ArgumentTypeError(
            'must be between %d and %d, got %d'
            % (MIN_RETURN_IF_NONE, MAX_RETURN_IF_NONE, value))
    return value


def git_ref(text):
    if not text or text.startswith('-'):
        raise argparse.ArgumentTypeError('invalid git reference %r' % text)
    return text


def build_parser():
    parser = argparse.ArgumentParser(
        prog='gzdev filter-build-and-test', allow_abbrev=False,
        description='Decide whether a change needs to be built and tested.')
    parser.add_argument('--build-platform', choices=PLATFORMS,
                        default='none')
    parser.add_argument('--build-system', choices=BUILD_SYSTEMS,
                        default='cmake')
    parser.add_argument('--return-if-none', type=return_code, metavar='N',
                        help='exit code when no build or tests are needed'
                        ' (%d-%d)' % (MIN_RETURN_IF_NONE, MAX_RETURN_IF_NONE))
    parser.add_argument('--base', type=git_ref, metavar='REF')
    parser.add_argument('--head', type=git_ref, metavar='REF')
    parser.add_argument('--repo-path', default='.', metavar='DIR')
    parser.add_argument('--junit-output', metavar='FILE',
                        help='JUnit report to write when no build or tests'
                        ' are needed')
    return parser


def parse_args(argv):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.head and not args.base:
        parser.error('--head requires --base')
    if args.build_platform == 'none' and not args.base:
        parser.error('--build-platform=none requires --base')
    return args


def main(argv=None, env=None, patterns_file=DEFAULT_PATTERNS_FILE):
    args = parse_args(argv)
    if env is None:
        env = os.environ
    log('build-platform=%s build-system=%s sections=[%s]' % (
        args.build_platform, args.build_system,
        ', '.join(active_sections(args.build_platform, args.build_system))))
    try:
        return decide(args, env, patterns_file)
    except (FilterBuildAndTestError, OSError) as ex:
        # OSError: a report that cannot be written
        log('cannot decide: %s' % ex)
        return EXIT_FAILURE


if __name__ == '__main__':
    sys.exit(main())

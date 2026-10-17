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
                [--build-platform=none]
                [--build-system=(cmake|bazel)]
                [--return-if-none=N]
                [--base=REF] [--head=REF]
                [--repo-path=DIR]

For now the answer is either "no build needed" or "build and run all tests":
a change needs neither a build nor tests when every file it touches matches the
patterns in plugins/config/filter-build-and-test.patterns.

Exit codes:
        0       the tool ran fine, the change needs a build and tests
        N       the tool ran fine, the change needs neither (--return-if-none)
        1       the tool could not decide (git, pattern file)
        2       bad arguments

Logs go to stderr. stdout is kept for the machine-readable result of later
versions and stays empty for now.

This module uses only the Python standard library so it can run on machines
without gzdev's requirements installed.
"""

import os
import re
import subprocess

PLATFORMS = ('none',)
BUILD_SYSTEMS = ('cmake', 'bazel')
KNOWN_SECTIONS = (('common',)
                  + tuple('build-system:' + s for s in BUILD_SYSTEMS)
                  + tuple('build-platform:' + p for p in PLATFORMS))
DEFAULT_PATTERNS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'config', 'filter-build-and-test.patterns')


class FilterBuildAndTestError(Exception):
    """The tool cannot decide; main() turns it into exit code 1."""


# --- patterns --------------------------------------------------------------

def compile_pattern(text, where):
    try:
        return re.compile(text)
    except re.error as ex:
        raise FilterBuildAndTestError('%s: invalid regular expression %r: %s'
                                      % (where, text, ex))


def load_patterns(path):
    """Return {section name: [compiled patterns]} read from a pattern file."""
    try:
        with open(path, encoding='utf-8') as patterns_file:
            lines = patterns_file.read().splitlines()
    except OSError as ex:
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
    patterns = []
    for name in active_sections(build_platform, build_system):
        patterns.extend(sections.get(name, []))
    return patterns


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
    return split_nul(git(repo_path, 'diff', '--name-only', '--no-renames',
                         '-z', *revisions))


def merge_base(repo_path, first, second):
    try:
        return git(repo_path, 'merge-base', first, second).strip()
    except FilterBuildAndTestError as ex:
        reason = str(ex)
        # merge-base fails without a message when the commits share no
        # history, which is what a clone too shallow to reach it looks like
        shallow = git(repo_path, 'rev-parse', '--is-shallow-repository')
        if shallow.strip() == 'true':
            reason += '; the clone is shallow, fetch more history'
        raise FilterBuildAndTestError(
            'cannot find the merge base of %s and %s: %s'
            % (first, second, reason))


def working_tree_changes(repo_path, base):
    """Changes since the merge-base, uncommitted and untracked included."""
    paths = diff_paths(repo_path, merge_base(repo_path, base, 'HEAD'))
    untracked = split_nul(git(repo_path, 'ls-files', '--others',
                              '--exclude-standard', '-z'))
    return paths + [path for path in untracked if path not in paths]


def explicit_changes(repo_path, base, head):
    # From a subdirectory, ls-files --others (and diff with diff.relative)
    # would list paths relative to it and miss the files outside it
    top = git(repo_path, 'rev-parse', '--show-toplevel').rstrip('\n')
    if head:
        return diff_paths(top, merge_base(top, base, head), head)
    return working_tree_changes(top, base)


def changed_files(args):
    """Return the changed paths."""
    return explicit_changes(args.repo_path, args.base, args.head)

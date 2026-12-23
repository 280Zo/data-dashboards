#!/usr/bin/env bash
# Fails if this Git repo holds, now or anywhere in its history, anything that belongs to one
# install rather than the shared platform: in commits, the index, the work tree, or untracked
# files that aren't ignored. Run it in the platform repo before every publish.
#
#   scripts/check-publishable.sh [--history-folders] [denylist-file]
#
# The optional denylist holds one owner-specific string per line (an org or app name, say),
# matched case-insensitively as fixed text; blank lines and lines starting with # are ignored.
# It's matched against file content in the index and the work tree, and, when history is
# checked (--history-folders or a remote, as for folders below), against every commit's content,
# author, committer and message.
# Keep the denylist in your instance repo, never in the platform repo.
#
# Source and pack folders: a path inside sources/<name>/ or packs/<name>/ must be one this
# script's publishable-folders.txt declares (an install's own sources and packs live in its
# instance folder). Checked in the index and
# untracked files; in every commit too with --history-folders, or whenever the repo has a remote
# (the fresh squashed repo before a publish; this local repo's own history, never pushed, still
# holds the folders that moved out).
set -euo pipefail

history_folders=false
if [[ "${1:-}" == --history-folders ]]; then
    history_folders=true
    shift
fi
denylist="${1:-}"
folders_file="$(cd "$(dirname "$0")" && pwd)/publishable-folders.txt"
if [[ ! -r "$folders_file" ]]; then
    echo "check-publishable: can't read $folders_file" >&2
    exit 2
fi
mapfile -t declared < <(grep -v -e '^[[:space:]]*$' -e '^[[:space:]]*#' "$folders_file" || true)
folder_rule='(^|/)(sources|packs)/([^/]+)/'
# folder_problem <path>: prints why the path's source or pack folder can't be published, or
# nothing (exit 1) when it can or isn't in one.
folder_problem() {
    local kind name d
    [[ "$1" =~ $folder_rule ]] || return 1
    kind=${BASH_REMATCH[2]} name=${BASH_REMATCH[3]}
    for d in "${declared[@]}"; do
        [[ "$d" == "$kind/$name" ]] && return 1
    done
    echo "is in an undeclared $kind folder ($kind/$name; see scripts/publishable-folders.txt)"
}
if [[ -n "$denylist" && ! -r "$denylist" ]]; then
    echo "check-publishable: can't read denylist $denylist" >&2
    exit 2
fi
git rev-parse --is-inside-work-tree >/dev/null
# A repo that can push (any remote set) always has its history's folders checked too.
remotes=$(git remote) || { echo "check-publishable: git remote failed" >&2; exit 2; }
[[ -n "$remotes" ]] && history_folders=true

problems=0
problem() {
    echo "NOT PUBLISHABLE: $1"
    problems=$((problems + 1))
}

forbidden='(^|/)\.env$|^secrets/|^docs/superpowers/|^\.superpowers/|^HANDOFF\.md$|(^|/)assets/.*\.zip$'
seed_csv='(^|/)seeds/[^/]+\.csv$'
# The one seed allowed data rows: remediation_deadlines.csv holding exactly the product default
# (not an install's own values), matched by the Git blob hash of that exact content.
default_deadlines_csv='(^|/)seeds/remediation_deadlines\.csv$'
default_deadlines_sha=$(printf 'severity,deadline_days\ncritical,7\nhigh,30\n' | git hash-object --stdin)

has_history=false
git rev-parse --verify -q HEAD >/dev/null && has_history=true

# Every path in the index, then every path in every commit, as NUL-terminated "sha<TAB>path"
# records. -z keeps each path as it is: Git otherwise quotes paths with non-ASCII or control
# characters (core.quotePath), and a newline would split one across lines, so the checks
# below would never see them. (ls-tree's --format quotes paths even with -z, so the default
# formats are parsed: "<mode> <sha> <stage>\t<path>" and "<mode> <type> <sha>\t<path>".)
# with_sha <field>: turns those records into "sha<TAB>path", the sha being word <field>.
with_sha() {
    local record meta words
    while IFS= read -r -d '' record; do
        meta=${record%%$'\t'*}
        read -r -a words <<<"$meta"
        printf '%s\t%s\0' "${words[$1]}" "${record#*$'\t'}"
    done
}
{
    git ls-files -s -z | with_sha 1
    if $has_history; then
        git rev-list --all | while read -r commit; do
            git ls-tree -r -z --full-tree "$commit" || exit 1
        done | with_sha 2
    fi
} | sort -z -u > "${TMPDIR:-/tmp}/check-publishable.$$"
trap 'rm -f "${TMPDIR:-/tmp}/check-publishable.$$" "${TMPDIR:-/tmp}/check-publishable-deny.$$" \
    "${TMPDIR:-/tmp}/check-publishable-untracked.$$" "${TMPDIR:-/tmp}/check-publishable-hits.$$" \
    "${TMPDIR:-/tmp}/check-publishable-index.$$"' EXIT

# A git command that errors must never read as "nothing found": stop, unpublishable.
git_failed() {
    echo "check-publishable: git $1 failed (exit $2); can't tell whether this repo is publishable" >&2
    exit 2
}

# git_grep <args...>: appends `git grep -l` hits to the hits file. Exit 1 is "no match"; any
# other failure stops the check.
hits="${TMPDIR:-/tmp}/check-publishable-hits.$$"
: > "$hits"
git_grep() {
    local rc=0
    git -c core.quotePath=false grep "$@" >> "$hits" || rc=$?
    (( rc <= 1 )) || git_failed grep "$rc"
}

while IFS= read -r -d '' record; do
    sha=${record%%$'\t'*}
    path=${record#*$'\t'}
    [[ -z "$path" ]] && continue
    if $history_folders && why=$(folder_problem "$path"); then
        problem "$path $why (blob ${sha:0:12})"
    fi
    if [[ "$path" =~ $forbidden ]]; then
        problem "$path is install-specific (blob ${sha:0:12})"
    elif [[ "$path" =~ $default_deadlines_csv && "$sha" == "$default_deadlines_sha" ]]; then
        continue
    elif [[ "$path" =~ $seed_csv ]] && [[ "$(git cat-file -t "$sha" 2>/dev/null)" == blob ]]; then
        rows=$(git cat-file -p "$sha" | grep -c . || true)
        if (( rows > 1 )); then
            problem "$path has data rows (blob ${sha:0:12}); the platform ships header-only seeds"
        fi
    fi
done < "${TMPDIR:-/tmp}/check-publishable.$$"

# Source and pack folders in the index (in history too with --history-folders, above).
if ! $history_folders; then
    index_list="${TMPDIR:-/tmp}/check-publishable-index.$$"
    rc=0
    git ls-files -z > "$index_list" || rc=$?
    (( rc == 0 )) || git_failed ls-files "$rc"
    while IFS= read -r -d '' path; do
        if [[ -n "$path" ]] && why=$(folder_problem "$path"); then
            problem "$path $why (staged)"
        fi
    done < "$index_list"
fi

# Files not yet added but not ignored are one `git add -A` from being published: the same path
# and seed rules, read from the work tree (they have no blob yet; hash-object without -w only
# computes the hash). Ignored files stay out.
untracked="${TMPDIR:-/tmp}/check-publishable-untracked.$$"
rc=0
git ls-files --others --exclude-standard -z > "$untracked" || rc=$?
(( rc == 0 )) || git_failed ls-files "$rc"
while IFS= read -r -d '' path; do
    [[ -z "$path" || ! -f "$path" ]] && continue
    if why=$(folder_problem "$path"); then
        problem "$path $why (untracked)"
    fi
    if [[ "$path" =~ $forbidden ]]; then
        problem "$path is install-specific (untracked)"
    elif [[ "$path" =~ $default_deadlines_csv \
            && "$(git hash-object -- "$path")" == "$default_deadlines_sha" ]]; then
        continue
    elif [[ "$path" =~ $seed_csv ]]; then
        rows=$(grep -c . < "$path" || true)
        if (( rows > 1 )); then
            problem "$path has data rows (untracked); the platform ships header-only seeds"
        fi
    fi
done < "$untracked"

if [[ -n "$denylist" ]]; then
    deny="${TMPDIR:-/tmp}/check-publishable-deny.$$"
    grep -v -e '^[[:space:]]*$' -e '^[[:space:]]*#' "$denylist" > "$deny" || true
    if [[ -s "$deny" ]]; then
        # The index (staged content), then the work tree: tracked files as they are now and
        # untracked files that aren't ignored.
        git_grep --cached -I -i -F -l -f "$deny"
        git_grep --untracked -I -i -F -l -f "$deny"
        # Every commit's content and metadata, when history is checked (--history-folders or a
        # remote): the fresh repo before a publish. This local repo's own history is never
        # published, and still holds what moved out of it.
        if $has_history && $history_folders; then
            # 200 commits at a time (xargs would turn "no match" into its own exit 123).
            rc=0
            commits=$(git rev-list --all) || rc=$?
            (( rc == 0 )) || git_failed rev-list "$rc"
            mapfile -t all_commits <<<"$commits"
            for ((i = 0; i < ${#all_commits[@]}; i += 200)); do
                git_grep -I -i -F -l -f "$deny" "${all_commits[@]:i:200}"
            done
            # Each commit's metadata too: author and committer names and emails as recorded
            # (no mailmap), and the whole message.
            for commit in "${all_commits[@]}"; do
                rc=0
                meta=$(git log -1 --no-mailmap --format='%an%n%ae%n%cn%n%ce%n%B' "$commit") \
                    || rc=$?
                (( rc == 0 )) || git_failed log "$rc"
                if grep -q -i -F -f "$deny" <<<"$meta"; then
                    problem "commit ${commit:0:12} metadata contains a denylisted string"
                fi
            done
        fi
        while IFS= read -r hit; do
            [[ -n "$hit" ]] && problem "$hit contains a denylisted string"
        done < <(sort -u "$hits")
    fi
fi

if (( problems > 0 )); then
    echo "$problems problem(s) found"
    exit 1
fi
echo "publishable"

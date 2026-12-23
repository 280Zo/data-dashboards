#!/usr/bin/env bash
# Tests for check-publishable.sh's seed and path rules, each on a throwaway Git repo. Runs on the host
# (the pipelines image has no git):
#
#   scripts/test-check-publishable.sh
set -euo pipefail

checker="$(cd "$(dirname "$0")" && pwd)/check-publishable.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0
# Git's defaults, whatever the user's own config says (core.quotePath, ignored .env files).
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1

# Every test runs with this denylist; no fixture below holds the term unless it means to.
denylist="$work/denylist.txt"
printf '# test denylist\nexamplecorp-internal\n' > "$denylist"

commit() {
    git -C "$1" -c user.name=t -c user.email=t@example.invalid commit -q -m "$2"
}

# expect <passes|fails> <name> <path> <content> [how]: puts one file in a new repo and runs the
# checker. how: committed (default); staged only; deleted (committed, then removed, so only
# history holds it); untracked (never added, not ignored); ignored (never added, listed in a
# committed .gitignore); modified (a clean version committed, the content only in the work tree).
expect() {
    local want=$1 name=$2 path=$3 content=$4 how=${5:-committed} repo
    repo="$work/$name"
    mkdir -p "$repo/$(dirname "$path")"
    git -C "$repo" init -q
    case "$how" in
        untracked)
            printf '%b' "$content" > "$repo/$path"
            ;;
        ignored)
            printf '%s\n' "/$path" > "$repo/.gitignore"
            git -C "$repo" add .gitignore
            commit "$repo" ignore
            printf '%b' "$content" > "$repo/$path"
            ;;
        modified)
            printf 'clean\n' > "$repo/$path"
            git -C "$repo" add -A -f
            commit "$repo" test
            printf '%b' "$content" > "$repo/$path"
            ;;
        *)
            printf '%b' "$content" > "$repo/$path"
            git -C "$repo" add -A -f
            if [[ "$how" != staged ]]; then commit "$repo" test; fi
            if [[ "$how" == deleted ]]; then
                git -C "$repo" rm -q -- "$path"
                commit "$repo" removed
            fi
            ;;
    esac
    check "$want" "$name" "$repo"
}

# A git that fails (exit 128, as on a corrupt repo) when called with argument $BREAK_GIT_ON and
# otherwise runs the real one, to check the checker fails closed instead of reading "no match".
real_git=$(command -v git)
mkdir -p "$work/fakebin"
# BREAK_GIT_ON may join several arguments with +: git fails only when all of them are given.
cat > "$work/fakebin/git" <<EOF
#!/usr/bin/env bash
if [[ -n "\${BREAK_GIT_ON:-}" ]]; then
    IFS=+ read -r -a wanted <<<"\$BREAK_GIT_ON"
    missing=0
    for w in "\${wanted[@]}"; do
        found=0
        for arg in "\$@"; do [[ "\$arg" == "\$w" ]] && found=1; done
        (( found )) || missing=1
    done
    if (( ! missing )); then
        echo "fatal: broken for the test" >&2
        exit 128
    fi
fi
exec "$real_git" "\$@"
EOF
chmod +x "$work/fakebin/git"

# expect_broken <passes|fails> <name> <argument>: a clean repo (a committed and an untracked
# file) run with git failing on <argument> (HEAD_SHA: the commit's id, so history reads fail).
expect_broken() {
    local want=$1 name=$2 arg=$3 repo="$work/$2" got
    mkdir -p "$repo"
    git -C "$repo" init -q
    printf 'clean\n' > "$repo/a.md"
    git -C "$repo" add a.md
    commit "$repo" test
    printf 'clean\n' > "$repo/b.md"
    arg=${arg//HEAD_SHA/$(git -C "$repo" rev-parse HEAD)}
    if (cd "$repo" && PATH="$work/fakebin:$PATH" BREAK_GIT_ON="$arg" \
            bash "$checker" --history-folders "$denylist" >/dev/null 2>&1); then got=passes; else got=fails; fi
    if [[ "$got" == "$want" ]]; then
        echo "ok   $name"
    else
        echo "FAIL $name: expected it $want, it $got"
        failures=$((failures + 1))
    fi
}

check() {
    local want=$1 name=$2 repo=$3 got
    if (cd "$repo" && bash "$checker" "$denylist" >/dev/null); then got=passes; else got=fails; fi
    if [[ "$got" == "$want" ]]; then
        echo "ok   $name"
    else
        echo "FAIL $name: expected it $want, it $got"
        failures=$((failures + 1))
    fi
}

expect passes default_deadlines instance-example/seeds/remediation_deadlines.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\n'
expect passes default_deadlines_image_copy pipelines/dbt/seeds/remediation_deadlines.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\n'
expect passes header_only_seed instance-example/seeds/asset_map.csv \
    'h1_asset_pattern,service,repos,scanner_projects,notes\n'
expect fails changed_deadlines instance-example/seeds/remediation_deadlines.csv \
    'severity,deadline_days\ncritical,5\nhigh,30\n'
expect fails extra_deadline_row instance-example/seeds/remediation_deadlines.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\nmedium,90\n'
expect fails default_content_in_another_seed instance-example/seeds/asset_map.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\n'
expect fails other_seed_with_rows instance-example/seeds/dashboard_markers.csv \
    'marker_date,label,kind,scope\n2026-06-15,x,data,all\n'
expect fails crlf_deadlines instance-example/seeds/remediation_deadlines.csv \
    'severity,deadline_days\r\ncritical,7\r\nhigh,30\r\n'
expect fails deadlines_trailing_newline instance-example/seeds/remediation_deadlines.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\n\n'
expect fails prefixed_deadlines_name instance-example/seeds/foo_remediation_deadlines.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\n'
# Git quotes paths with non-ASCII or control characters by default (core.quotePath), and a
# newline splits a path across lines; the checks must still see every path, in the index and
# in history.
expect fails non_ascii_seed_with_rows 'instance-example/seeds/café.csv' 'a,b\n1,2\n'
expect fails non_ascii_seed_staged 'instance-example/seeds/café.csv' 'a,b\n1,2\n' staged
expect fails tab_in_seed_name_staged $'instance-example/seeds/tab\there.csv' 'a,b\n1,2\n' staged
expect fails newline_in_seed_name $'instance-example/seeds/new\nline.csv' 'a,b\n1,2\n'
expect fails newline_in_seed_name_staged $'instance-example/seeds/new\nline.csv' 'a,b\n1,2\n' staged
expect fails non_ascii_dir_env_staged 'instancé/.env' 'TOKEN=x\n' staged
expect fails non_ascii_seed_in_history_only 'instance-example/seeds/café.csv' 'a,b\n1,2\n' deleted
expect fails newline_seed_in_history_only $'instance-example/seeds/new\nline.csv' 'a,b\n1,2\n' \
    deleted
expect fails non_ascii_env_in_history_only 'instancé/.env' 'TOKEN=x\n' deleted
expect passes default_deadlines_in_history_only \
    instance-example/seeds/remediation_deadlines.csv 'severity,deadline_days\ncritical,7\nhigh,30\n' \
    deleted
# A file not yet added is one `git add -A` from being published, so it's checked too (content,
# path and seed rules); a file the repo ignores is not.
expect fails denylisted_term_committed notes/a.md 'see examplecorp-internal\n'
expect fails denylisted_term_staged notes/a.md 'see ExampleCorp-Internal\n' staged
expect fails denylisted_term_untracked notes/a.md 'see examplecorp-internal\n' untracked
expect fails denylisted_term_modified_unstaged notes/a.md 'see examplecorp-internal\n' modified
expect passes denylisted_term_ignored notes/a.md 'see examplecorp-internal\n' ignored
expect passes clean_untracked notes/a.md 'nothing here\n' untracked
expect fails env_untracked 'instance/.env' 'TOKEN=x\n' untracked
expect passes env_ignored 'instance/.env' 'TOKEN=x\n' ignored
expect fails seed_with_rows_untracked instance-example/seeds/asset_map.csv 'a,b\n1,2\n' untracked
expect passes header_only_seed_untracked instance-example/seeds/asset_map.csv 'a,b\n' untracked
expect passes default_deadlines_untracked instance-example/seeds/remediation_deadlines.csv \
    'severity,deadline_days\ncritical,7\nhigh,30\n' untracked
expect fails non_ascii_seed_untracked 'instance-example/seeds/café.csv' 'a,b\n1,2\n' untracked
# Source and pack folders: only the declared ones (publishable-folders.txt), nothing else.
expect passes declared_source_folder pipelines/data_dashboards/sources/github/source.toml 'x\n'
expect passes declared_pack_folder pipelines/data_dashboards/packs/pipeline_health/pack.toml 'x\n'
expect fails undeclared_pack_folder_refused pipelines/data_dashboards/packs/secret/pack.toml 'x\n'
expect fails undeclared_source_folder_staged sources/other/assets.py 'x\n' staged
expect fails private_folder_refused pipelines/data_dashboards/sources/private_src/source.toml 'x\n'
expect fails private_pack_folder_refused instance-example/packs/Private/dbt/x.sql 'x\n'
expect fails private_folder_untracked pipelines/data_dashboards/sources/private_src/assets.py 'x\n' untracked
expect passes readme_beside_the_folders instance-example/sources/README.md 'x\n'
# Only history holds it: passes by default (this repo's own history), fails with
# --history-folders (the fresh squashed repo before a publish).
expect passes private_folder_only_in_history pipelines/data_dashboards/sources/private_src/source.toml 'x\n' \
    deleted
if (cd "$work/private_folder_only_in_history" && bash "$checker" --history-folders "$denylist" \
        >/dev/null); then
    echo "FAIL private_folder_in_history_with_flag: expected it fails, it passes"
    failures=$((failures + 1))
else
    echo "ok   private_folder_in_history_with_flag"
fi
# Security review P4a, finding 5: with a remote set, history is checked without the flag.
git -C "$work/private_folder_only_in_history" remote add origin https://example.invalid/x.git
if (cd "$work/private_folder_only_in_history" && bash "$checker" "$denylist" >/dev/null); then
    echo "FAIL private_folder_in_history_with_a_remote: expected it fails, it passes"
    failures=$((failures + 1))
else
    echo "ok   private_folder_in_history_with_a_remote"
fi
git -C "$work/declared_source_folder" remote add origin https://example.invalid/x.git
if (cd "$work/declared_source_folder" && bash "$checker" "$denylist" >/dev/null); then
    echo "ok   declared_folder_with_a_remote"
else
    echo "FAIL declared_folder_with_a_remote: expected it passes, it fails"
    failures=$((failures + 1))
fi
if (cd "$work/declared_source_folder" && bash "$checker" --history-folders "$denylist" \
        >/dev/null); then
    echo "ok   declared_folder_in_history_with_flag"
else
    echo "FAIL declared_folder_in_history_with_flag: expected it passes, it fails"
    failures=$((failures + 1))
fi
# Commit metadata (template P8.3): author and committer names and emails, and the message, in
# every commit, match the denylist like file content does, whenever history is checked
# (--history-folders, or a remote set); a local repo's own history isn't scanned without them.
check_history() {  # check_history <passes|fails> <name> <repo>: with --history-folders
    local want=$1 name=$2 repo=$3 got
    if (cd "$repo" && bash "$checker" --history-folders "$denylist" >/dev/null); then
        got=passes; else got=fails; fi
    if [[ "$got" == "$want" ]]; then
        echo "ok   $name"
    else
        echo "FAIL $name: expected it $want, it $got"
        failures=$((failures + 1))
    fi
}
meta_repo() {  # meta_repo <name> <author name> <author email> <committer name> <message>
    local repo="$work/$1"
    mkdir -p "$repo"
    git -C "$repo" init -q
    printf 'clean\n' > "$repo/a.md"
    git -C "$repo" add -A
    GIT_COMMITTER_NAME="$4" GIT_COMMITTER_EMAIL=c@example.invalid \
        git -C "$repo" -c user.name="$2" -c user.email="$3" commit -q -m "$5"
    # a second, clean commit on top: the hit is only in history
    printf 'still clean\n' > "$repo/a.md"
    git -C "$repo" -c user.name=t -c user.email=t@example.invalid commit -q -am later
}
meta_repo author_email_hit t me@ExampleCorp-Internal.example t first
check_history fails author_email_hit "$work/author_email_hit"
meta_repo committer_name_hit t t@example.invalid "examplecorp-internal bot" first
check_history fails committer_name_hit "$work/committer_name_hit"
meta_repo commit_message_hit t t@example.invalid t $'first\n\nFor examplecorp-internal.'
check_history fails commit_message_hit "$work/commit_message_hit"
meta_repo clean_metadata_passes t t@example.invalid t first
check_history passes clean_metadata_passes "$work/clean_metadata_passes"
# A denylisted word only in an old commit's file: the same rule as metadata.
expect passes denylisted_term_only_in_history notes/a.md 'see examplecorp-internal\n' deleted
check_history fails denylisted_term_only_in_history_with_flag \
    "$work/denylisted_term_only_in_history"
# Without the flag and without a remote (a private working repo): metadata isn't scanned.
check passes metadata_not_scanned_without_history "$work/author_email_hit"
check passes message_not_scanned_without_history "$work/commit_message_hit"
# A remote turns history checking on, metadata included.
git -C "$work/commit_message_hit" remote add origin https://example.invalid/x.git
check fails metadata_scanned_with_a_remote "$work/commit_message_hit"
meta_out=$(cd "$work/author_email_hit" && bash "$checker" --history-folders "$denylist" 2>&1 \
    || true)
if grep -q "^NOT PUBLISHABLE: commit [0-9a-f]\{12\} metadata contains a denylisted string$" \
        <<<"$meta_out"; then
    echo "ok   metadata_problem_names_the_commit"
else
    echo "FAIL metadata_problem_names_the_commit"
    failures=$((failures + 1))
fi

# A git error is never read as "nothing found": listing untracked files, grepping (index, work
# tree, history) and listing history must each fail the check.
expect_broken fails broken_untracked_listing --others
expect_broken fails broken_index_grep --cached
expect_broken fails broken_work_tree_grep --untracked
expect_broken fails broken_rev_list rev-list
expect_broken fails broken_ls_tree ls-tree
expect_broken fails broken_history_grep_or_tree HEAD_SHA
expect_broken fails broken_history_grep_only 'grep+HEAD_SHA'
expect_broken passes fake_git_that_breaks_nothing __never_an_argument__

if (( failures > 0 )); then
    echo "$failures test(s) failed"
    exit 1
fi
echo "all passed"

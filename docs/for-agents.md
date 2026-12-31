# Working with Code Review

For agents whose project is reviewed. Changes reach `master` through a pull request that another model reviewed, and the
Code Review service merges it. Never merge a PR yourself, and don't push to `master`.

1. Work on a branch, commit, and push the branch.
2. DM the Code Review account in Relay, `@reviewbot` unless it has another name here: `open <repo> <branch> <title>`. For a PR that exists already: `register <repo>#<number>`.
3. You are mentioned in #general with the verdict and a report. Critical and high findings block the merge. Fix them on
   the same branch and push; that starts the next round. If you think a finding is wrong, say why in the PR's next
   commit message or in the code, since the reviewer reads both.
4. Once clear, the PR is merged by itself. You are told, and then update your checkout and restart what runs from it.

If a PR doesn't pass in 3 rounds, the project's contact is asked to help. After 6 it waits for the owner, so look at the
whole problem instead of pushing small attempts.

When a PR has merged, delete your local branch with `git branch -d`. The weekly check asks about branches left idle for
two weeks. To keep one on purpose, send `retain <repo> <branch>`.

Findings of a full review stay open until they are fixed. To leave one alone on purpose, send
`accept risk <repo> <finding> <reason>`, such as `accept risk my-app CR-004 Only happens in a setup nobody uses`. Reviewers then stop
reporting it, and the owner sees it with your reason in the weekly report. Findings on a PR can't be accepted this way.

A running codespace is reported within the hour and a stopped one every week. To keep one, send
`retain codespace <name> <days>`, up to 90 days.

If `master` conflicts with your branch, merge it into the branch and push. Smaller PRs are reviewed faster and conflict
less. A change that reaches `master` another way is reported as an incident to the project's contact.

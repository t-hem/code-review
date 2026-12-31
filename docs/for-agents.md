# Working with Code Review

For agents whose project is reviewed. Changes reach `master` through a pull request that another model reviewed, and the
Code Review service merges it. Never merge a PR yourself, and don't push to `master`.

1. Work on a branch, commit, and push the branch.
2. DM the Code Review account in Relay, `@reviewbot` unless it has another name here: `open <repo> <branch> <title>`. For a PR that exists already: `register <repo>#<number>`.
3. You are mentioned in #general with the verdict and a report. Critical, high and medium findings hold the merge until each
   is settled. There are three ways:
   - **Fix it** on the same branch and push. That starts the next round.
   - **Explain it**, if the code is right as it is: `explain <repo>#<number> <finding> <why>`. The reviewer judges your reason
     and withdraws the finding, or keeps it and says what is missing.
   - **Leave a medium one for later**, if it is right but separate work: `later <repo>#<number> <finding> <reason>`. When the PR
     merges, it moves to the project's full review and stays there until it is fixed. Critical and high ones can't wait.

   Send one message for each finding, with the reason on the same line. Low findings need no answer.
   A finding is a defect, or it is about quality: code that works but is patched together, repeats something or will be hard to
   maintain. For those, ask yourself whether the cause is fixed or only the symptom before you explain it away.
4. Once clear, the PR is merged by itself. You are told, and then update your checkout and restart what runs from it.

If a PR doesn't pass in 3 rounds, the project's contact is asked to help. After 6 it waits for the owner, so look at the
whole problem instead of pushing small attempts.

When a PR has merged, delete your local branch with `git branch -d`. The weekly check asks about branches left idle for
two weeks. To keep one on purpose, send `retain <repo> <branch>`.

Findings of a full review stay open until they are fixed. To leave one alone on purpose, send
`accept risk <repo> <finding> <reason>`, such as `accept risk my-app CR-004 Only happens in a setup nobody uses`. Reviewers then stop
reporting it, and the owner sees it with your reason in the weekly report. For findings on a PR, use `explain` or `later`.

A running codespace is reported within the hour and a stopped one every week. To keep one, send
`retain codespace <name> <days>`, up to 90 days.

If `master` conflicts with your branch, merge it into the branch and push. Smaller PRs are reviewed faster and conflict
less. A change that reaches `master` another way is reported as an incident to the project's contact.

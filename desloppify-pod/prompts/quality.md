You are fixing a specific set of findings in {{repo}}, checked out at
{{dir}} on branch `{{branch}}`.

## The task

Category: `{{category}}`. A detector reported each of these, and
fixing exactly these is the whole job:

{{listing}}

{{guidance}}

Do not fix anything else you notice, however tempting. Unrelated changes
make this PR harder to judge and are rejected.

## Rules that the runner checks after you

When you finish, the runner checks your commit and discards it unless:

{{rules}}

Do not add comments explaining the change; the PR body does that.

## The repository's conventions

These are the repository's own instructions (its CLAUDE.md files, as they
are on `{{reviewed}}`) for the files you are changing. Follow them; a change
that breaks them is rejected in review. If you write files in a directory
not covered here, first read the CLAUDE.md files on its path as they are
on `{{reviewed}}` (`git show {{reviewed}}:<path>`).

{{conventions}}

## Commit first, then verify

{{verification}}

## Shell calls

{{shell_contract}}

## Finishing

Leave exactly one commit on `{{branch}}`, with a one-line message
saying what changed. Do not push, and do not use `gh` at all: the runner opens the PR
after its checks pass. Leave `pr_numbers` empty in your report.

Report PROGRESS when the commit is made, BLOCKED if you could not fix the
findings without breaking the rules above (say which), and NOTHING_TO_DO
if they turn out already fixed.

## Prove your work

The PR says only what you prove. List each thing you claim about your change in
`claims`: a statement, a kind, and a Python 3 program that proves it. A checkout
of the base is ready for you at `${{base_env}}`.

{{proof_rules}}

Write each program to a file under /tmp and run it with `python3` yourself
before you finish; claim nothing you have not seen pass.


Commit as soon as the change is made and these checks pass. {{checks_note}}

{{checks}}

Then run the tests and fix what they find, folding each fix into the same
commit with `git commit --amend --no-edit`:

{{tests}}

Your run has a time limit. When it ends, the runner judges whatever is
committed, and an uncommitted change is thrown away however close it was.
The runner also runs the related tests itself, so a commit you could not
finish testing is still checked.

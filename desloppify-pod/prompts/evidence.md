## Before/after evidence

If your change touches anything a user sees, show it. In `{{where}}/` write:

- `seed.test.ts`: a test that creates exactly the data your change's pages need,
  run with `{{seed}}`. It writes the users it made, as
  {"name": id}, to the file `${{users_env}}` names;
- `scenarios.json`: the pages to show and as whom, e.g.
  `[{"name": "tutor-dashboard", "path": "/tutor", "user": "tutor"}]`
  ({{defaults}} unless you list `viewports`).

Every change that touches UI files ({{ui}}) is rendered, even one you expect
nothing a user sees to change, such as removing unused exports or types:
render the pages that use those files, and a diff showing no change is the
proof. A UI change without scenarios that render gets no PR.

Run `quality-evidence-preview`. It seeds and renders every scenario without
your change (from the base checkout) and with it, as the runner will, and lists
a before, an after and a diff image for each page with how much of it changed.
Open every one of those images with the Read tool and look at it. Refine the
seed until each page shows the state your change affects, not an empty page,
an onboarding screen or a modal, and render every page your change touches.

Then report each page in `screens`: its shot id as the preview lists it,
whether it visibly changed, and what you saw. The runner checks that your last
preview rendered the change as you committed it, that you opened the before,
after and diff image of every page, and that what you say changed matches the
diff you were shown; if not, there is no PR. So preview again after your last
commit. A page your change breaks, or a console error or failed request it adds,
is refused. The PR shows the images and what you saw beside them, and lists
the UI files you changed beside the pages you rendered.

That directory is never committed: it is ignored, the runner moves it out
before its checks, and a commit that includes it is refused. Your own type
and lint checks do see it, so keep the seed type-correct rather than changing
app code to satisfy it.

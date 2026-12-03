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

Run `quality-evidence-preview` to seed and render them on your change, then
look at the screenshots it lists. Refine the seed until each page shows the
state your change affects, not an empty page, an onboarding screen or a
modal. Render every page your change touches. The runner seeds and renders
the same scenarios without your change and with it: a page your change
breaks, or a console error or failed request it adds, is refused. The PR
shows the before, after and diff images, and lists the UI files you changed
beside the pages you rendered.

That directory is never committed: it is ignored, the runner moves it out
before its checks, and a commit that includes it is refused. Your own type
and lint checks do see it, so keep the seed type-correct rather than changing
app code to satisfy it.
{{agent_notes}}

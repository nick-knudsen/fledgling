# Agent instructions

## Changelog

`CHANGELOG.md` feeds the site's "What's New" popup through `parse_changelog` in `api.py`, so its structure matters.

### Versions
- Every merge to main deploys, so every merge is a release with its own version.
- While working on a branch, add entries under `## Unreleased` at the top of the file.
- Just before merging to main, rename `## Unreleased` to `## X.Y.Z - YYYY-MM-DD` (the merge date), set the same version
  in `pyproject.toml`, and run `uv lock`. `main` must never have an `Unreleased` section.
- Keep releases newest first and never rename a published version. The popup shows every release above the last one a
  user dismissed, matching on the version.
- Leave the date-only entries from before 1.0.0 as they are.

Follow semver, treating the HTTP API (`/api/*`) as the public interface:
- **Major**: breaks an API consumer, such as removing or renaming an endpoint, parameter or response field, changing its
  type or meaning, or rejecting input that used to be accepted.
- **Minor**: adds an endpoint, optional parameter, response field, or user-facing feature.
- **Patch**: everything else, including fixes, internal changes, and visual tweaks.

Start the `### Internal` bullet for a breaking API change with `**Breaking:**`.

### Sections
- Put user-facing changes under `### Added`, `### Changed`, `### Fixed`, or `### Removed`, written in plain language
  for users of the site.
- Put changes only developers care about (pipeline, infrastructure, CI, dependencies, refactors, API details) under
  `### Internal`. The popup leaves these out. The heading must match exactly, including capitalization.
- Split a change that has both a user-facing effect and technical detail into one entry in each section.
- Every bullet must be under a `###` heading; the popup drops bullets placed directly under a release.

## Walkthrough

The site tour is the `steps` array in `static/app.js`. When you add, change or remove a user-facing feature, check
whether the tour should change with it:

- A new control or view may deserve its own stop, or a mention in an existing one.
- A changed feature can leave a stop's wording, order or `selector` out of date. A stop whose selector matches nothing
  is skipped without an error.
- A removed feature needs its stop removed.

Put the choice to Nick before you finish: name the stops affected, draft the wording for each, and recommend whether to
add, change, remove or leave them. Don't change stops without an answer, except to update a `selector` you renamed. If
no stop is affected, say so in one line.

When stops change, keep the "Explore & Plan" stop first among those that need search results, or update
`FIRST_RESULTS_STEP`, which finds it by its selector. Then run through the whole tour, forwards and back, at desktop and
phone widths.

## Screenshots

A pull request with a visual change includes screenshots. Commit the images to the long-lived `screenshots` branch,
which holds only images and is never merged, under `pr-<number>/`. Link each one in the PR description by commit, not
by branch, so later pushes can't break it:
`https://raw.githubusercontent.com/nick-knudsen/fledgling/<commit>/pr-<number>/<name>.png`. Add commits on top of
that branch; don't rewrite or force-push it.

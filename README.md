# Screenshots for pull requests

This branch holds only images. It has no code, shares no history with `main`, and is never merged.

- Each pull request gets its own folder: `pr-<number>/`.
- A pull request's description links its images by commit, not by branch, so later pushes here can't change or
  break them:
  `https://raw.githubusercontent.com/nick-knudsen/fledgling/<commit>/pr-<number>/<name>.png`
- Add new commits on top. Don't rewrite or force-push this branch, because older descriptions point at its commits.

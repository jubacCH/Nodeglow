# Website

Source of <https://jubacch.github.io/Nodeglow/>. Built and deployed by `.github/workflows/pages.yml` on every push to
`main` that changes one of its sources; pull requests build it without deploying.

| Page | Comes from |
|---|---|
| Features, integrations | `README.md` (sections "Features" and "Integrations") |
| Changelog, current version | `CHANGELOG.md` |
| News, RSS feed | `site/news/YYYY-MM-DD-slug.md`, first line `# Title` |
| Screenshots | `docs/screenshots/` |
| Colours | `frontend/src/styles/tokens.gen.css` |

So there is nothing to keep in step by hand, except news posts. The build fails when a section it needs is missing.

```sh
pip install -r site/requirements.txt
python site/build.py          # → site/dist
python -m http.server -d site/dist
```

# Contributing to Vellakshya

Start with the [open SWoC issues](https://github.com/ManoharVit/Vellakshya/issues?q=is%3Aissue%20is%3Aopen%20label%3ASWoC). Each issue lists the expected behavior, the code involved and how to verify the change.

## Pick an issue

Check the assignee and recent comments before starting. If someone is already working on the same code, ask where you can help. Otherwise, leave a short comment describing your approach and the test you plan to add.

| Label | Typical work |
| --- | --- |
| `difficulty: easy` | Fix one input or keyboard interaction |
| `difficulty: medium` | Keep browser and API behavior consistent |
| `difficulty: hard` | Remap PDF links or manage page rendering |

These labels describe the estimated scope of the work. Maintainers apply the SWoC and difficulty labels.

If you found a different problem, [search existing issues](https://github.com/ManoharVit/Vellakshya/issues?q=is%3Aissue) before [opening a report](https://github.com/ManoharVit/Vellakshya/issues/new/choose). Use a synthetic document and remove personal information from screenshots and logs. Report security concerns privately to the maintainer. Keep sensitive details out of public issues.

## Run Vellakshya locally

[Fork the repository](https://github.com/ManoharVit/Vellakshya/fork). Replace `YOUR_USERNAME` with your GitHub username. Use a branch name that describes your change.

```sh
git clone https://github.com/YOUR_USERNAME/Vellakshya.git
cd Vellakshya
git remote add upstream https://github.com/ManoharVit/Vellakshya.git
git switch -c fix/7-offline-crop
```

Use Python 3.12 and Node.js 20 to match [CI](.github/workflows/ci-full.yml). On macOS or Linux, create and activate a virtual environment.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
```

On Windows, use PowerShell for this step.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

From the repository root, install the dependencies and start the server.

```sh
python -m pip install -r requirements-dev.txt
npm ci
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Open [the workstation](http://127.0.0.1:8000). Local development uses SQLite by default. For OCR, install Tesseract and the language data your test documents need. See [local development](README.md#local-development) for Docker and PostgreSQL setup.

## Find the code

| Area | Start here |
| --- | --- |
| Browser controls and offline PDF operations | [app.js](app/static/js/app.js) |
| PDF editing, conversion and page operations | [Services](app/services/) |
| HTTP endpoints | [FastAPI application](app/main.py) and [API modules](app/api/) |
| Document analysis and offline glossaries | [Document processing](app/ai/) |
| Examples and expected behavior | [Tests](tests/) and [technical notes](docs/) |

Keep changes focused on the issue. Preserve deterministic document processing and keep document contents away from external model providers. For UI changes, check keyboard navigation and the mobile layout.

## Test the change

For a bug fix, reproduce the failure first. Add a regression test that fails before your fix and passes afterward.

For example, [offline cropping in #7](https://github.com/ManoharVit/Vellakshya/issues/7) needs a check of the saved PDF. Open a three-page PDF with different page sizes. Make the crop API unavailable, select page 2 and trim 12 points from the left. Reopen the output and compare all three crop boxes. Only page 2 should change. Check that Undo restores the original boxes.

Run the checks that cover your change. For the crop example, the first command checks the Python service. The browser test file is where you can add coverage for offline behavior.

```sh
python -m pytest tests/test_pdf_services.py::test_crop_pages_box_and_margins
npx playwright install chromium
npx playwright test tests/e2e/crop_controls.spec.js
```

Playwright starts the local server when needed. Run these broader checks as appropriate.

| Area | Commands |
| --- | --- |
| Python | `ruff check .` and `ruff format --check .` |
| Document analysis types | `mypy app/ai` |
| Backend suite | `python -m pytest tests/ -v` |
| Frontend unit tests | `npm run test:unit` |
| Browser and API tests | `npx playwright test` |

## Open a pull request

Review your diff and stage only the files you intended to change. For the crop example, a commit message could be `fix: honor selected pages when cropping offline`.

```sh
git diff --cached
git commit -m "fix: honor selected pages when cropping offline"
git push -u origin HEAD
```

Open a pull request from your fork against `ManoharVit/Vellakshya:main`. Use `Closes #7` if your change fully resolves that issue, or `Refs #7` for partial work. Replace the number with your issue.

Describe what changed, list the checks you ran and explain any gaps. For visible changes, include screenshots using sample data. Respond to review comments on the same branch and credit people whose work you used.

Contributions are submitted under the [Apache License 2.0](LICENSE).

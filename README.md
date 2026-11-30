# PathCite: AI Pathology Assistant

PathCite looks at one small patch of colorectal tissue, stained with H&E, and says which of 9 tissue types it most resembles. It also gives a score for how strongly the model favours that answer.

> **Research use only. Not a medical device and not a diagnosis.** The score is the model's raw softmax output, not the chance of being right. The model has no "not tissue" class, so any image gets one of 9 labels.

## Features

PathCite has two parts: a tissue classifier for H&E patches, and a review tool that fact-checks what a doctor says in a recorded consultation against a cancer evidence corpus.

| Feature | What it does |
|---|---|
| **Tissue classification** | A fine-tuned ResNet-18 labels a 224×224 colorectal H&E patch as one of 9 tissue types, with a model score, an "uncertain" flag below 0.70 and all 9 class probabilities. |
| **Slide bench** | 72 bundled sample slides (8 per class) to click or drag onto a microscope-style stage, or drop your own PNG, JPEG or TIFF (up to 10 MB). |
| **Transcript import** | Diarized transcripts from Deepgram, AWS Transcribe, WhisperX or OpenAI, with suggested speaker roles you can change. Includes 15 synthetic sample conversations, with the checker test cases listed first. |
| **Jev triage** | Each doctor sentence is sorted into small talk, a medical claim or a possible transcription error, streamed turn by turn. Content-free filler is skipped without being sent anywhere. |
| **Transcription fixes** | For a possible transcription error, Luna suggests what was probably said ("breast low" → "Breslow"). You accept it, type your own, or confirm the original. The correction is shown inline with the original struck through, and **Undo** brings the question back. |
| **Claim fact-checking** | Every medical claim is checked against NICE, PubMed and WikiDoc evidence (9,543 chunks). Luna writes the searches, hybrid search (local BM25 + pgvector) finds passages, Luna judges each source and Jev gives one confidence. Verdicts: accurate, inaccurate, incomplete, not verified or sources disagree. |
| **Review margin** | Highlights in the transcript are linked to Docs-style cards with the verdict, issue, suggested wording, a "Needs your review" banner and sources grouped by supports / contradicts / unclear. Resolve, disagree, reply, and step through claims with Previous / Next. |
| **Export** | Download the whole review as JSON: every card, its triage scores, answers, corrections (and whether Luna or you wrote them) and check results. |
| **Evidence corpus pipeline** | An offline script chunks, dedupes, quality-filters and embeds the corpus, then stores it in Postgres + pgvector (a local database, a hosted one, or Supabase). |
| **Evals** | Live evals for evidence search (6 variants on 100 claims) and for Jev triage (hard cases, checker transcripts, Cancer-Myth). See [Evals](#evals). |
| **Privacy** | Images and transcripts are processed in memory and never written to disk or logged. Only doctor-turn text is sent to the model providers. |
| **Deployable** | The backend ships as a Docker image (CPU-only torch). The frontend is a static Vite build, and browser access is controlled with `CORS_ORIGINS`. |

## What the model sees

The 9 classes come from the NCT-CRC-HE-100K colorectal histology set. Each patch is 224×224 px at 0.5 µm/px.

![The nine tissue classes: adipose, background, debris, lymphocytes, mucus, smooth muscle, normal mucosa, stroma and tumor epithelium](docs/images/tissue-classes.jpg)

## What it does

Each row below shows a bundled slide, the folder it came from (the true label), the model's reading and the score. The tick on each ruler marks the 0.70 "uncertain" threshold. Pink means the model disagreed with the folder label.

![Slides with their true label, the model's reading and a score ruler](docs/images/classification-examples.png)

These are the first two slides of each class, unfiltered, so the misses are real. Across all 72 bundled slides the model gets 59 right (82%). STR is the weakest class (2 of 8). Don't read that as a benchmark.

## What has been built so far

### Model (`model/`)
- A timm `resnet18`, fine-tuned on NCT-CRC colorectal H&E patches. Weights are in `model/resnet18_finetuned_v2.pt` (colour augmentation + label smoothing); the training notebook is `CancerCheckResnetFinetune.ipynb`.
- Class order: 0 ADI, 1 BACK, 2 DEB, 3 LYM, 4 MUC, 5 MUS, 6 NORM, 7 STR, 8 TUM. The mapping was verified against the dataset.
- Notebook external test: accuracy 0.954, macro-F1 0.936, STR recall 0.639.
- Preprocessing is `Resize((224,224))`, ToTensor, ImageNet mean/std.

### Backend (`backend/`)
FastAPI service with `GET /health` and `POST /predict`. It was planned in [`docs/PRD.md`](docs/PRD.md) and built through 8 GitHub issues (#1 to #8, all closed).
- Accepts one PNG, JPEG or TIFF up to 10 MB; the format is detected from the content, not the file name.
- Handles EXIF rotation, 16-bit images, alpha channels, first TIFF frame, and a pixel cap against decompression bombs.
- Returns the label, tissue code, score, an `uncertain` flag (score below 0.7), all 9 probabilities, size warnings and the model version.
- Errors are always `{detail, code}` JSON (413, 415, 422, 500, 503).
- Privacy: images are decoded in memory only, never written to disk or logged.
- 70 offline tests, plus an opt-in smoke test on a Hugging Face dataset (`pytest -m hf -s`).

Details and the full API are in [`backend/README.md`](backend/README.md).

### Frontend (`frontend/`)
Vue 3, TypeScript, Tailwind v4 and shadcn-vue, styled as a microscope bench.
- A folder tree of 72 sample slides (9 class folders of 8) on the left. Pick one by click, Enter or drag.
- A circular "stage" where the slide lands, with a 25 µm scale bar for bundled slides and a toggle for the full square patch.
- The reading shows the tissue name, the score on a ruler, all 9 class probabilities, and whether the model matches the slide's label.
- You can also drop your own image. While a slide is on the stage you have to clear it first.
- 28 unit tests; type-check and build are clean.

Details are in [`frontend/README.md`](frontend/README.md).

## Evals

The transcript fact checker has two live evals. Both use synthetic, AI-written test cases graded by an LLM judge or by AI-written gold labels, not by pathologists. Treat them as a way to compare variants, not as absolute accuracy.

### Evidence search (`backend/evals/search/`)

100 claims across 6 cancers (90 the corpus covers, 10 it doesn't), searched against the local Postgres + pgvector corpus (9,543 chunks). Luna grades each retrieved passage 0/1/2, where 2 means it directly settles the claim. Scored on the top 8 passages, which is what `/check` uses. Run on 2026-11-29: all 100 claims scored, 0 timeouts. Full report: [`backend/evals/search/results/2026-11-29T033201Z.md`](backend/evals/search/results/2026-11-29T033201Z.md).

| Variant | What is searched | Hit@8 | Recall@8 | NDCG@8 | MRR | Search p50 / p95 |
|---|---|---:|---:|---:|---:|---:|
| `v1_hybrid_claim` | the raw claim, hybrid | 0.84 | 0.61 | 0.66 | 0.68 | 0.40 / 0.77 s |
| `v2_hybrid_queries` | claim + Luna's queries, hybrid | 0.91 | 0.65 | 0.69 | 0.71 | 0.38 / 0.73 s |
| `vec_claim` | the raw claim, vector only | 0.83 | 0.59 | 0.71 | 0.68 | 0.29 / 0.61 s |
| `vec_queries` | claim + Luna's queries, vector only | 0.89 | 0.64 | 0.73 | 0.66 | 0.29 / 0.62 s |
| `v3_terms_cancer` | Luna's key terms, cancer filter | 0.91 | 0.65 | 0.74 | 0.74 | 0.33 / 0.63 s |
| **`v4_bm25`** (used by `/check`) | v3 plan, local BM25 keywords + vector | **0.93** | **0.72** | **0.78** | **0.74** | 0.31 / 0.63 s |

- **Hit@8:** at least one grade-2 passage in the top 8. **Recall@8:** share of the known grade-2 passages found. **MRR:** 1 / rank of the first grade-2 passage. Recall only counts passages some variant retrieved, so it is optimistic.
- **Claims the corpus doesn't cover:** no variant returned a grade-2 passage for any of the 10, which is the right outcome; those claims should come back "Not verified".
- **By cancer (`v4_bm25`):** prostate and thyroid 1.00 hit, breast and melanoma 0.93, colorectal and lymphoma 0.87, the weakest corpus coverage.
- **Latency** includes the OpenAI embedding call; the Postgres search itself takes about 10–30 ms.

### Jev triage (`backend/evals/triage/`)

Jev decides whether each doctor sentence is small talk, a medical claim or a possible transcription error. Shipped variant: `rule+criteria` (a local rule for short context-dependent replies, plus kind criteria in the prompt). Model `jev-1.14.0`, mean of 3 runs on 2026-11-28. Details: [`backend/evals/triage/README.md`](backend/evals/triage/README.md).

| Set | Claim recall | Claim precision | Skip precision | Skip recall | Transcription recall |
|---|---:|---:|---:|---:|---:|
| Hard cases (76 tricky sentences) | 100% | 84.1% | 100% | 82.1% | n/a |
| Checker-test transcripts (66 spans) | 100% | 100% | 100% | 100% | 100% |
| Cancer-Myth statements (583 rows) | 100% | n/a | n/a | n/a | n/a |

- **Claim recall is the number that matters most:** a missed claim is never fact-checked. Extra claims only cost a check.
- **Weak spots on the hard cases:** plans stated as facts are skipped correctly only 66.7% of the time, and patient-specific results 91.7%. In both cases they're sent to the checker, which is the safe direction.
- **Cancer-Myth** ([`Cancer-Myth/Cancer-Myth`](https://huggingface.co/datasets/Cancer-Myth/Cancer-Myth), CC-BY-4.0): every one of the 367 distinct myth statements was triaged as a claim.

## Run it

Backend:

```
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Frontend (in a second terminal):

```
cd frontend
npm install
npm run dev
```

Open http://localhost:5173. The dev server proxies `/api/*` to the backend on port 8000.

Tests: `pytest` in `backend/`, `npm test` in `frontend/`.

## Known limits

- **Domain shift.** On the NCT-CRC set the model scores about 82% through the API. On a different colorectal set (`dpdl-benchmark/colorectal_histology`, 350 images) it scores 8% and predicts MUC for most of them. Other stains, scanners and organs are out of distribution.
- **Uncalibrated score.** Confidence is overconfident under shift, and the `uncertain` flag catches only some wrong answers. A calibration set was held out in training but never used.
- **No out-of-distribution check.** Any image gets a tissue label.
- **STR is the weakest class.**

## Not built yet

Azure storage for slides, auth, batch upload, dark mode, confidence calibration and out-of-distribution detection.

## Credits

Sample slides are from the NCT-CRC-HE-100K / CRC-VAL-HE-7K colorectal histology set: Kather et al., CC-BY-4.0. The figures above are rendered from those slides.

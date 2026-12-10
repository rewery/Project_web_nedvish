# FAIR assistant: language-model configuration

The chat supports two modes:

- **Gemini mode** is the primary mode whenever `FAIR_LLM_API_KEY` is configured. Gemini interprets free-form Russian requests, context, negations, hard constraints and soft preferences into validated structured criteria. The backend applies those criteria to the catalogue, calculates matches and ranks results.
- **Rules fallback** is retained only as a degraded mode when Gemini is not configured or a Gemini request/response fails validation. The API response now reports the actual `assistant_engine` (`gemini`, `rules_fallback`, or `rules`), plus `gemini_configured` and `gemini_used`. When fallback happens despite a configured key, `engine_notice` warns the client instead of silently pretending Gemini handled the request.

## Render environment variables

Set these variables on the `Project_web_nedvish-3` web service:

| Variable | Required | Meaning |
|---|---:|---|
| `FAIR_LLM_API_KEY` | yes | Gemini API key from Google AI Studio |
| `FAIR_LLM_MODEL` | no | Defaults to `gemini-3.1-flash-lite` |
| `FAIR_LLM_BASE_URL` | no | Defaults to `https://generativelanguage.googleapis.com/v1beta/openai` |

Example shape (replace the values with the provider's actual credentials and model):

```text
FAIR_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
FAIR_LLM_MODEL=gemini-3.1-flash-lite
FAIR_LLM_API_KEY=<secret>
```

Do not commit the API key to GitHub or put it in frontend JavaScript. Configure it only as a secret environment variable in Render.

## Safety and data handling

The model is asked to return JSON, not SQL or executable code. The backend whitelists supported filter names and validates numeric ranges before any query is built. The model cannot directly execute database queries or change listing data. If Gemini fails, FAIR may use the deterministic parser as a fallback, but the response explicitly identifies that fallback. Strong natural-language prohibitions such as “первый этаж категорически не подходит” are also enforced by a backend safety check so they cannot be demoted to soft preferences by the model.

The model receives the current search filters, the current user message, and up to the last eight chat messages. Do not send sensitive personal data in apartment-search messages.

## Current limitations

The LLM does not make up listing facts. Questions about market overpricing are answered only from comparable records already in the FAIR catalogue. With demo listings, such results are not a statement about the whole Yoshkar-Ola market. Only the Gemini API key is required to enable free-form language understanding; model and endpoint defaults are already configured. The free tier has usage limits and may be unavailable in some Google AI Studio projects.

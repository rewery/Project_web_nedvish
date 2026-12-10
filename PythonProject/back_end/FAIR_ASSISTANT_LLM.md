# FAIR assistant: language-model configuration

The chat supports two modes:

- **Rules mode** works without credentials. It recognizes a limited set of explicit Russian apartment-search phrases and keeps structured filters between turns.
- **LLM mode** uses Google Gemini API on its free tier by default, through the OpenAI-compatible Chat Completions endpoint to understand paraphrases, typos, conversational follow-ups, independent questions and requests to change/remove criteria. The model only interprets the request; apartment search, price analysis and ranking remain on the FAIR backend.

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

The model is asked to return JSON, not SQL or executable code. The backend whitelists supported filter names and validates numeric ranges before any query is built. The model cannot directly execute database queries or change listing data. If the provider is unavailable, times out, returns malformed JSON, or is not configured, FAIR falls back to the deterministic parser.

The model receives the current search filters, the current user message, and up to the last eight chat messages. Do not send sensitive personal data in apartment-search messages.

## Current limitations

The LLM does not make up listing facts. Questions about market overpricing are answered only from comparable records already in the FAIR catalogue. With demo listings, such results are not a statement about the whole Yoshkar-Ola market. Only the Gemini API key is required to enable free-form language understanding; model and endpoint defaults are already configured. The free tier has usage limits and may be unavailable in some Google AI Studio projects.

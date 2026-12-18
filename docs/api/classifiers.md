# Classifiers

Avalanche's workflow-author classification API. A classifier sends a state and typed questions to a decision service, its **provider**, and gets probabilities back. TypeSafe is the default; [OpenAI Decisions](#openai-decisions) and [Gemini Decision](#gemini-decision) are the other providers. See [workflows](workflows.md) for node calls, composition, and workflow defaults, and [inputs and context](inputs-context.md) for ordinary step injection. Classifier state and questions are JSON data; they are distinct from [agent signatures](agents.md#signature-declarations).

## Classifier step

```python
ava.classifier_step(
    *,
    questions: dict[str, JsonValue] | None = None,
    input_model: type[pydantic.BaseModel] | None = None,
    classifier: (
        ava.classifiers.TypeSafe
        | ava.classifiers.OpenAIDecisions
        | ava.classifiers.GeminiDecision
        | None
    ) = None,
    model: str | None = None,
    timeout: float | None = None,
    slug: str | None = None,
)
```

Returns a decorator that turns a function into a single-output workflow step. Use `@ava.classifier_step(...)` or `@ava.classifier_step()`, not the bare decorator. `JsonValue` means a JSON-compatible value.

| Parameter | Default and behavior |
| --- | --- |
| `questions` | `None`; optional nonempty question mapping in the [shapes below](#question-shapes). Validated and snapshotted at decoration. If absent, supply questions on calls. |
| `input_model` | `None`; optional Pydantic model **class**, including `RootModel`, used to validate each call's state. Not a model instance. Its serialization schema must be constructible at decoration. |
| `classifier` | `None` inherits the workflow default, else TypeSafe; otherwise a [provider](#classifier-providers) such as `ava.classifiers.TypeSafe()`. |
| `model` | `None` inherits (see [resolution](#workflow-defaults-and-credentials)); otherwise a nonblank model name of the provider in use. |
| `timeout` | `None` inherits; otherwise positive finite seconds per HTTP operation, not a whole-step deadline. |
| `slug` | `None`; optional node identifier, following [ordinary node rules](workflows.md). |

The body must declare exactly `*, classifier: ava.Classifier`, with no default. Avalanche injects it and removes it from the step's public call signature. Synchronous and asynchronous bodies are accepted; awaitable results are awaited. The body decides what to return or persist:

```python
import avalanche as ava

@ava.classifier_step(
    questions={
        "department": {
            "type": "choice",
            "criteria": {"support": "Support request", "sales": "Purchase request"},
        }
    }
)
async def classify_ticket(ticket: dict, *, classifier: ava.Classifier) -> str:
    result = await classifier(state=ticket)
    return result.choices["department"].choice
```

Python step annotations describe workflow inputs/results; `input_model` separately describes the state sent on each classifier call. The decorator performs no automatic routing or application-table writes.

### Workflow defaults and credentials

Declare `classifier_defaults={"classifier": ..., "model": ..., "timeout": ...}` on [the workflow decorator](workflows.md). Only these three keys are allowed, and each is optional.

| Key | Default | Constraint |
| --- | --- | --- |
| `classifier` | `ava.classifiers.TypeSafe()` | A [provider](#classifier-providers). |
| `model` | The provider's default model (`"jev-latest"` for TypeSafe) | Nonempty, non-whitespace-only string. |
| `timeout` | `10.0` | Positive finite seconds per HTTP operation. |

The step wins over the workflow default:

- **Classifier:** the step's `classifier=`, else the workflow's, else TypeSafe.
- **Model:** a level that sets `classifier=` takes its model from that same level, else from that provider's default model. A model set in the workflow defaults is never applied to a classifier chosen on the step. A step that sets only `model=` keeps the workflow's classifier.
- **Timeout:** the step's, else the workflow's, else `10.0`.

`model=` and `timeout=` without any `classifier=` mean TypeSafe, as they always have. The provider is set in code only: no environment variable selects it, and Avalanche never falls back to another provider.

`None` values and extra keys are invalid in workflow defaults. `agent_defaults` does not configure classifiers. Avalanche supplies the resolved model explicitly, so the TypeSafe SDK's `TYPESAFE_DEFAULT_MODEL` environment variable does not replace it. Calls have no per-call classifier, model or timeout override. The vendor SDK retains its default retry behavior; Avalanche does not add another retry layer.

Runtime calls require the key of the provider in use, and only that key: `TYPESAFE_API_KEY` for TypeSafe, `OPENAI_API_KEY` for OpenAI Decisions, `GEMINI_API_KEY` for Gemini Decision. If the variable is absent, the executing process loads the nearest `.env` from its working directory upward without overriding existing variables. An existing blank variable does not trigger that lookup and fails the credential check with an error naming the variable. Declaration/import does not require credentials; distributed workers need their own accessible credentials.

## Classifier providers

`ava.classifiers` holds the providers, the way `ava.runtimes` holds agent runtimes. The set is closed: you cannot plug in your own provider.

| Provider | Default model | Key | Package |
| --- | --- | --- | --- |
| `ava.classifiers.TypeSafe()` | `jev-latest` | `TYPESAFE_API_KEY` | `typesafe-sdk`, in the base install |
| `ava.classifiers.OpenAIDecisions()` | `gpt-6-luna` | `OPENAI_API_KEY` | `openai` 3.37 or later, from the `openai` extra |
| `ava.classifiers.GeminiDecision()` | `gemini-decision-1` | `GEMINI_API_KEY` | `google-genai` 3.2.0 or later, from the `gemini` extra |

```python
@ava.classifier_step(
    questions=QUESTIONS, classifier=ava.classifiers.TypeSafe(), model="jev-1.14.0"
)
async def classify_ticket(ticket: dict, *, classifier: ava.Classifier) -> str: ...
```

A provider value is frozen and JSON-serializable. It is recorded with the model and timeout in the step's declaration (`runtime.classifier`, for example `{"kind": "typesafe"}`), so each recorded classifier call shows which provider and model answered. Declarations recorded before providers were named carry no `classifier` and read as TypeSafe.

A question the provider cannot take is refused with `ClassifierStepError` naming the question and the limit: when the step is declared if its questions and provider are known then, otherwise at the call, before any request. TypeSafe takes every valid [question shape](#question-shapes).

### OpenAI Decisions

`ava.classifiers.OpenAIDecisions()` calls OpenAI's Decisions API (`POST /v1/decisions`) through the `openai` package. Install it with `avalanche-ai[openai]`; without it the call fails with an error naming the extra. Set `OPENAI_API_KEY`. The only model OpenAI serves today is `gpt-6-luna`, the default.

```python
@ava.classifier_step(questions=QUESTIONS, classifier=ava.classifiers.OpenAIDecisions())
async def classify_ticket(ticket: dict, *, classifier: ava.Classifier) -> str: ...
```

The result is the same `ava.ClassificationResult`. A noul is sent as a predicate, a choice with each option's criteria as its description, and a score with its criteria as level labels. Questions are sent in order without their names and answers are matched back by position, so any question name works. Missing instructions are sent as empty text. The score legend is the declared criteria. Probabilities and scores come back with two decimal places.

Refused before any request, with the question named:

| Shape | Limit |
| --- | --- |
| Choice | 2 to 255 options; an option's criteria is text or `None` |
| Score | 2 to 10 levels; each level is text |
| Noul | no `true`/`false` criteria; put them in the instructions |
| Instructions | text, a JSON object or a list of JSON objects |
| Questions per call | at most 400 |
| State | text, a JSON object or a list of JSON objects (refused at the call) |

If OpenAI refuses to answer one question, the whole call fails with `ClassifierStepExecutionError` naming that question; no partial result is returned. API errors name the error class and HTTP status only, for example `OpenAI RateLimitError (HTTP 429)`. `timeout` applies to each HTTP attempt; the `openai` package retries connection errors, timeouts, 408, 409, 429 and 5xx responses twice by default.

### Gemini Decision

`ava.classifiers.GeminiDecision()` calls Google's Gemini Decision service, in beta on the `v1beta` Gemini Developer API (not Vertex AI); its limits and response may still change. It needs the `gemini` extra (`uv add 'avalanche-ai[gemini]'`, `google-genai` 3.2.0 or later) in the process that makes the call; without it the call fails with `ClassifierStepExecutionError` naming the extra. Avalanche passes `GEMINI_API_KEY` to the SDK itself, so `GOOGLE_API_KEY` is never used. `timeout` is the SDK's per-request timeout, and the SDK keeps its default retries.

| Limit | Rule |
| --- | --- |
| `instructions` | Required, non-empty text on every question. Structured JSON is refused. |
| Noul `criteria` | Text descriptions, sent as Gemini's `true_description` and `false_description`. |
| Choice `criteria` | 2 to 255 options with text descriptions; `None` is sent as an empty description. An option name takes at most 128 characters and 512 UTF-8 bytes, without leading or trailing whitespace, control characters or non-ASCII spaces. |
| Score `criteria` | 2 to 255 non-empty text levels. |
| Questions per call | At most 1,000. |
| State | Sent as text; a JSON object or array is serialized to a JSON string. No images, audio, video or PDF. |

Question names are not limited: Avalanche sends Gemini positional question IDs and maps the answers back. In the result, Choice probabilities keep the declared option order, Noul lies in `[0.01, 0.99]` and Gemini's extra Noul confidence is dropped, probabilities are unrounded (totals must sum to 1 within `5e-10` per option), `model` is the requested model because Gemini reports none, and `usage.output_tokens` is `0`. An input blocked by Gemini's safety filters fails the call with `ClassifierStepExecutionError` carrying only Gemini's reason code.

## Injected Classifier call

```python
result = await classifier(
    state=state,        # required: text, JSON object, or JSON array
    questions=None,    # optional complete replacement question mapping
)  # -> ava.ClassificationResult
```

Both arguments are keyword-only. Await calls inside the step body; the injected classifier cannot be used after the body finishes. The framework manages its resources.

`state` must be text, a JSON object, or a JSON array. Nested values may be strings, booleans, integers, finite floats, null, lists, and dictionaries with string keys. Top-level null/numbers/booleans, Python-only values such as tuples, sets, datetimes and Pydantic instances, non-string keys, and cycles are rejected. Serialize application models explicitly, for example `item.model_dump(mode="json")`. Read [workflow files](files-directories.md) into appropriate content before supplying classifier state; file objects are not JSON state.

With `input_model`, Avalanche first checks JSON compatibility, then validates against that model as JSON. It sends the model's `model_dump(mode="json", by_alias=True)`, including defaults and aliases, after rechecking the content shape. The author's model validators/configuration control coercion; declaring `input_model` does not force it to be strict. Invalid state fails before any request.

| Step questions | Call questions | Effective questions |
| --- | --- | --- |
| Mapping | Omitted or `None` | Step defaults. |
| `None` | Mapping | Call mapping. |
| Mapping | Mapping | Complete replacement, not a merge. |
| `None` | Omitted or `None` | Error before any request. |

An explicit empty or malformed mapping fails rather than falling back. Step defaults are snapshotted at decoration; call questions are validated and copied. Later mutations to the original defaults do not change the declaration.

## Question shapes

Supply a nonempty dictionary mapping nonempty question IDs to JSON dictionaries. Each question requires its `type` discriminator; unknown types and extra fields are rejected. Ordinary question IDs and option names must have at least one character; unlike model names, whitespace-only strings are not specially rejected.

In this section, **content** means text, a JSON object, or a JSON array with the nested-value rules above; **description** means content or `None`. Bare numeric/Boolean descriptions are not accepted, though they may appear inside structured content.

| Shape | Field | Type and default |
| --- | --- | --- |
| Choice | `type` | Required `"choice"`. |
| | `instructions` | Description; default `None`. |
| | `criteria` | Required nonempty mapping of nonempty option names to descriptions. |
| Noul | `type` | Required `"noul"`. |
| | `instructions` | Description; default `None`. |
| | `criteria` | Mapping with only `"true"` and/or `"false"` keys to descriptions, or `None`; default `None`. Either key, both keys, or an empty mapping is allowed. |
| Score | `type` | Required `"score"`. |
| | `instructions` | Description; default `None`. |
| | `criteria` | Required ordered list of at least two content values. Null level descriptions are not allowed. |

```python
questions = {
    "category": {
        "type": "choice",
        "instructions": "Select the best category.",
        "criteria": {"bug": "Broken behavior", "request": "Requested capability"},
    },
    "urgent": {"type": "noul", "criteria": {"true": "Needs immediate action"}},
    "impact": {"type": "score", "criteria": ["Minor", "Moderate", "Major"]},
}
```

Choice selects an option; Noul returns the probability of true, not a Boolean decision; Score returns an expected zero-based level, not a rounded label. Instructions and descriptions can remain structured JSON.

`ChoiceQuestion`, `NoulQuestion`, and `ScoreQuestion` from `avalanche.classifier` are validated models of these shapes, but the decorator/call boundary expects **JSON dictionaries, not nested model instances**. If using those models to assemble questions, serialize each to a dictionary with `model_dump(mode="json")` before passing it. Model field validation is strict, forbids extra fields and nonfinite numbers, and rejects invalid shapes with Pydantic validation errors.

## ClassificationResult

An awaited call returns `ava.ClassificationResult`. Read answers by the supplied question IDs:

```python
category = result.choices["category"].choice
urgent_probability = result.nouls["urgent"].noul
impact_score = result.scores["impact"].score
input_tokens = result.usage.input_tokens
```

| Field/property | Type | Meaning |
| --- | --- | --- |
| `model` | Nonempty `str` | Model reported by the service; may differ from the requested name. |
| `answers` | Nonempty mapping of IDs to `ChoiceAnswer \| NoulAnswer \| ScoreAnswer` | Every returned answer. |
| `usage` | `ClassificationUsage` | Token usage; individual counts may be unknown. |
| `choices` | `dict[str, ChoiceAnswer]` | Read-only property returning a new filtered dictionary; answer objects are not deep-copied. |
| `nouls` | `dict[str, NoulAnswer]` | Corresponding Noul filter. |
| `scores` | `dict[str, ScoreAnswer]` | Corresponding Score filter. |

`model`, `answers`, and `usage` are required result fields. Result/answer/usage model classes are available from `avalanche.classifier`. They use strict Pydantic validation, forbid extra fields and nonfinite numbers, and prevent field reassignment; nested dictionaries/lists are not deeply immutable. Use `result.model_dump(mode="json")` for JSON-shaped application output.

### Returned answer fields

Every field below is required. A probability is a finite number in `[0, 1]`.

| Answer | Field | Value |
| --- | --- | --- |
| `ChoiceAnswer` | `type` | `"choice"`. |
| | `choice` | Selected option name. |
| | `probabilities` | Mapping of option names to probabilities. |
| | `confidence` | Service confidence in `[0, 1]`; not inferred from the chosen probability by Avalanche. |
| `NoulAnswer` | `type` | `"noul"`. |
| | `noul` | Probability of true. |
| `ScoreAnswer` | `type` | `"score"`. |
| | `score` | Finite probability-weighted zero-based level. |
| | `legend` | Mapping of string indices `"0"` through `str(n-1)` to the declared content levels; at least two entries. |
| | `probabilities` | Mapping of those same indices to probabilities. |
| | `confidence` | Service confidence in `[0, 1]`. |

Choice must identify an option with the highest probability (ties allowed, within tolerance `1e-5`). Score must lie in `[0, n-1]`. When a call returns, Avalanche also checks the numbers against the provider's own rounding: Choice/Score probability totals must be positive and sum to 1, and Score must equal `sum(index * probability)`, within what that provider's rounding can explain. TypeSafe rounds to two decimals, so a total may differ from 1 by `0.005 * number_of_options + 1e-12`. Gemini Decision does not round; Avalanche allows `5e-10 * number_of_options + 1e-12`. Avalanche does not renormalize.

Before returning, Avalanche checks the raw response against the supplied questions: answer IDs and types must match exactly, Choice option sets must match, and Score legends must preserve every declared level. Malformed responses fail rather than silently losing unknown answers or options.

### Usage fields

| `ClassificationUsage` field | Type | Default |
| --- | --- | --- |
| `input_tokens` | Nonnegative `int \| None` | `None`. |
| `output_tokens` | Nonnegative `int \| None` | `None`. |

Unknown usage is `None`, not zero.

## Errors

`ava.ClassifierStepError` and `ava.ClassifierStepExecutionError` are separate direct `RuntimeError` subclasses.

| Error | Caller-visible condition |
| --- | --- |
| `ClassifierStepError` | Invalid decorator options, a declared question the provider cannot take, invalid injected `classifier` parameter, an attempt to override the injected classifier, or use after the step has finished. |
| `ClassifierStepExecutionError` | Invalid call state/questions (including missing questions), `input_model` validation failure, a call question the provider cannot take, a missing key (the message names the variable), a missing provider package (the message names the extra), SDK/network failure, invalid service response, or resource cleanup failure without an earlier body error. |
| `asyncio.CancelledError` | Cancellation propagates without conversion. |

Declaration errors are raised while decorating; invalid call inputs fail before a request. Execution messages include the step name and a sanitized error description rather than raw state, credentials, or server-echoed text. Exceptions from the surrounding user-written step body propagate as body errors.

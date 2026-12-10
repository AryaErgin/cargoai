"""Single-call structured-output adapter shared by optional document models."""
import json

import openai
from pydantic import ValidationError

from sourcing.exceptions import CarrierExtractionError


def request_structure(model, timeout, messages, contract, schema_name, *, client=None):
    def request(api):
        return api.responses.create(model=model, input=messages, temperature=0, reasoning={"effort": "none"},
            text={"format": {"type": "json_schema", "name": schema_name, "strict": True,
                             "schema": contract.model_json_schema()}})
    try:
        if client is None:
            with openai.OpenAI(timeout=timeout, max_retries=0) as api:
                response = request(api)
        else:
            response = request(client)
    except (TimeoutError, openai.APITimeoutError):
        raise CarrierExtractionError("LLM_TIMEOUT") from None
    except Exception:
        raise CarrierExtractionError("LLM_ERROR") from None
    if any(getattr(part, "type", None) == "refusal" for out in getattr(response, "output", ())
           for part in getattr(out, "content", ())):
        raise CarrierExtractionError("REFUSAL")
    try:
        data = json.loads(response.output_text)
    except (AttributeError, TypeError, ValueError):
        raise CarrierExtractionError("INVALID_JSON") from None
    try:
        return contract.model_validate(data).model_dump(mode="json")
    except ValidationError:
        raise CarrierExtractionError("SCHEMA_MISMATCH") from None

from typing import Annotated, Protocol

from pydantic import Field, model_validator

from sourcing.quote_contract import StrictModel


class Region(StrictModel):
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    bbox: Annotated[list[Annotated[float, Field(ge=0, le=1)]], Field(min_length=4, max_length=4)]

    @model_validator(mode="after")
    def positive_region(self):
        left, top, right, bottom = self.bbox
        if left >= right or top >= bottom:
            raise ValueError("Image box must have positive area")
        return self


class ImageTranscript(StrictModel):
    lines: Annotated[list[Region], Field(max_length=500)]


class ImageTranscriber(Protocol):
    def transcribe(self, content: bytes) -> dict: ...

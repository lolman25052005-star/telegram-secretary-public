"""Typed SDK responses for existing offline owner tests; no clients or I/O."""
from openai.types.responses import Response, ResponseOutputMessage, ResponseOutputText


def completed_response(text, *, status="completed"):
    # model_construct also permits deliberately invalid text in rejection tests.
    return Response.model_construct(status=status, output=[ResponseOutputMessage.model_construct(
        id="msg_synthetic", type="message", role="assistant", status="completed",
        content=[ResponseOutputText.model_construct(type="output_text", text=text, annotations=[])])])

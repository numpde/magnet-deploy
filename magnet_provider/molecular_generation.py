"""Keep E01/E02 sampling and public reports outside SDK worker transport."""

from dataclasses import asdict
from hashlib import sha256

from provider_core.payload import EncodedPayload

from magnet_provider.generation_result import GenerationResultTooLarge, generation_result
from magnet_provider.report import JsonReportCodec, MAX_REPORT_BYTES, decimal_text
from magnet_provider.scientific_generation import DecodeOptions


# Both reviewed implementations use this fixed policy, independent of Job text.
DECODE = DecodeOptions(96, 1, 100, 1, True, None, 0.9, 0.9, True)


async def generate(
    calls, interpretation, *, attempt_key, require_execution,
    implementation, request_type, method, result_format, model_input,
):
    digest = sha256(f"magnet.{implementation}.seed.v1\0".encode() + attempt_key.encode()).digest()
    seed = int.from_bytes(digest[:8], "big") & (2**63 - 1)
    generated = await calls.invoke(
        method=method, scientific_input=request_type(interpretation.value, DECODE, seed),
        require_execution=require_execution,
    )
    decode = asdict(DECODE)
    for name in ("temperature", "top_p"):
        decode[name] = decimal_text(decode[name])
    document = generation_result(
        generated.candidates,
        context={"schema_id": result_format, "provider_attempt_key": attempt_key, "interpretation": interpretation.provenance},
        model_input=model_input(interpretation.value), decode=decode, seed=seed, verbosity=interpretation.verbosity,
    )
    result = EncodedPayload(codec=JsonReportCodec(result_format), value=document)
    if len(result.content) > MAX_REPORT_BYTES:
        raise GenerationResultTooLarge
    return result

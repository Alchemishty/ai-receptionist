from receptionist.adapters.fakes.tracing import RecordingTracer


async def test_recording_tracer_records_spans_and_errors() -> None:
    """Fails if tests can't assert that a step was traced or failed."""
    tracer = RecordingTracer()
    async with tracer.span("screener.extract", turn_index=1) as span:
        span.set(result="timeout")
        span.error("slow")
    assert tracer.spans[0].name == "screener.extract"
    assert tracer.spans[0].attributes == {"turn_index": 1, "result": "timeout"}
    assert tracer.spans[0].errors == ["slow"]

"""Propagação do contexto de trace pela fila SQS.

O evaluation-service grava o `traceparent` nos MessageAttributes da mensagem.
O span de processamento do analytics-service tem de nascer FILHO desse
contexto: é o que o coloca no mesmo trace distribuído no APM.
"""
import json

import pytest
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

_EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def provider():
    # O provider global só pode ser definido uma vez por processo.
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(_EXPORTER))
    trace.set_tracer_provider(tp)
    yield tp


@pytest.fixture(autouse=True)
def limpa_spans():
    _EXPORTER.clear()


def mensagem_com_trace(parent_ctx, body):
    carrier = {}
    propagate.inject(carrier, context=parent_ctx)
    return {
        "MessageId": "m-trace",
        "ReceiptHandle": "rh-trace",
        "Body": json.dumps(body),
        "MessageAttributes": {
            k: {"DataType": "String", "StringValue": v} for k, v in carrier.items()
        },
    }


EVENTO = {"user_id": "u-1", "flag_name": "f", "result": True, "timestamp": "2026-12-01T00:00:00Z"}


def test_span_de_consumo_e_filho_do_span_de_envio(svc):
    produtor = trace.get_tracer("teste")
    with produtor.start_as_current_span("send fila-teste", kind=SpanKind.PRODUCER) as envio:
        msg = mensagem_com_trace(trace.set_span_in_context(envio), EVENTO)

    svc.module.process_message(msg)

    consumo = [s for s in _EXPORTER.get_finished_spans() if s.kind == SpanKind.CONSUMER]
    assert len(consumo) == 1
    span = consumo[0]
    assert span.name == "process fila-teste"
    assert span.context.trace_id == envio.get_span_context().trace_id
    assert span.parent.span_id == envio.get_span_context().span_id
    assert span.attributes["messaging.system"] == "aws_sqs"
    svc.dynamodb.put_item.assert_called_once()


def test_mensagem_sem_trace_abre_trace_novo(svc):
    msg = {"MessageId": "m-1", "ReceiptHandle": "rh-1", "Body": json.dumps(EVENTO)}

    svc.module.process_message(msg)

    span = [s for s in _EXPORTER.get_finished_spans() if s.kind == SpanKind.CONSUMER][0]
    assert span.parent is None
    svc.dynamodb.put_item.assert_called_once()


def test_erro_no_processamento_marca_o_span(svc):
    msg = {"MessageId": "m-x", "ReceiptHandle": "rh-x", "Body": "isto não é json"}

    svc.module.process_message(msg)

    span = [s for s in _EXPORTER.get_finished_spans() if s.kind == SpanKind.CONSUMER][0]
    assert span.status.status_code == StatusCode.ERROR
    svc.dynamodb.put_item.assert_not_called()


def test_receive_pede_os_atributos_da_mensagem(svc):
    class Parar(BaseException):
        pass

    svc.sqs.receive_message.side_effect = [Parar()]
    with pytest.raises(Parar):
        svc.module.sqs_worker_loop()
    _, kwargs = svc.sqs.receive_message.call_args
    assert kwargs["MessageAttributeNames"] == ["All"]

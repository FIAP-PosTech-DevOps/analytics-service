import os
import sys
import threading
import json
import uuid
import time
import logging
import boto3
from botocore.exceptions import NoCredentialsError, ClientError
from flask import Flask, jsonify
from dotenv import load_dotenv
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.trace import SpanKind, Status, StatusCode

# Configura o logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
log = logging.getLogger(__name__)

# Carrega .env para desenvolvimento local
load_dotenv()

# --- Configuração ---
AWS_REGION = os.getenv("AWS_REGION")
SQS_QUEUE_URL = os.getenv("AWS_SQS_URL")
DYNAMODB_TABLE_NAME = os.getenv("AWS_DYNAMODB_TABLE")

if not all([AWS_REGION, SQS_QUEUE_URL, DYNAMODB_TABLE_NAME]):
    log.critical("Erro: AWS_REGION, AWS_SQS_URL, e AWS_DYNAMODB_TABLE devem ser definidos.")
    sys.exit(1)

# --- Clientes Boto3 ---
# Se AWS_ENDPOINT_URL for definida (LocalStack), o Boto3 a utilizará.
# Na AWS real, a variável será None e o Boto3 apontará para os serviços oficiais.
ENDPOINT_URL = os.getenv("AWS_ENDPOINT_URL")

try:
    session = boto3.Session(region_name=AWS_REGION)
    sqs_client = session.client("sqs", endpoint_url=ENDPOINT_URL)
    dynamodb_client = session.client("dynamodb", endpoint_url=ENDPOINT_URL)

    if ENDPOINT_URL:
        log.info(f"Clientes Boto3 inicializados apontando para o endpoint customizado: {ENDPOINT_URL}")
    else:
        log.info(f"Clientes Boto3 inicializados na região {AWS_REGION} (AWS Nativo)")

except NoCredentialsError:
    log.critical("Credenciais da AWS não encontradas. Verifique seu ambiente.")
    sys.exit(1)
except Exception as e:
    log.critical(f"Erro ao inicializar o Boto3: {e}")
    sys.exit(1)


# --- Telemetria ---
# A instrumentação automática (opentelemetry-instrument, no Dockerfile) cobre
# Flask e boto3. O que ela não faz é ligar a mensagem ao trace de quem a
# enviou: o evaluation-service grava o `traceparent` nos MessageAttributes
# (sqs.go) e aqui ele é extraído para abrir o span de consumo como FILHO do
# span de envio. É isso que coloca o analytics-service no mesmo trace
# distribuído e no Service Map do APM.
tracer = trace.get_tracer("analytics-service")
QUEUE_NAME = SQS_QUEUE_URL.rstrip("/").rsplit("/", 1)[-1]


def trace_context_from(message):
    """ Extrai o contexto W3C (traceparent/tracestate) dos MessageAttributes """
    carrier = {
        name: attr.get("StringValue")
        for name, attr in message.get("MessageAttributes", {}).items()
        if attr.get("DataType") == "String"
    }
    return propagate.extract(carrier)


# --- SQS Worker ---

def process_message(message):
    """ Processa uma única mensagem SQS e a insere no DynamoDB """
    with tracer.start_as_current_span(
        f"process {QUEUE_NAME}",
        context=trace_context_from(message),
        kind=SpanKind.CONSUMER,
        attributes={
            "messaging.system": "aws_sqs",
            "messaging.destination.name": QUEUE_NAME,
            "messaging.operation.type": "process",
            "messaging.message.id": message.get("MessageId", ""),
        },
    ) as span:
        _process_message(message, span)


def _process_message(message, span):
    try:
        log.info(f"Processando mensagem ID: {message['MessageId']}")
        body = json.loads(message['Body'])

        # Gera um ID único para o item no DynamoDB
        event_id = str(uuid.uuid4())

        # Constrói o item no formato do DynamoDB
        item = {
            'event_id': {'S': event_id},
            'user_id': {'S': body['user_id']},
            'flag_name': {'S': body['flag_name']},
            'result': {'BOOL': body['result']},
            'timestamp': {'S': body['timestamp']}
        }

        # Insere no DynamoDB
        dynamodb_client.put_item(
            TableName=DYNAMODB_TABLE_NAME,
            Item=item
        )

        log.info(f"Evento {event_id} (Flag: {body['flag_name']}) salvo no DynamoDB.")

        # Se tudo deu certo, deleta a mensagem da fila
        sqs_client.delete_message(
            QueueUrl=SQS_QUEUE_URL,
            ReceiptHandle=message['ReceiptHandle']
        )

    except json.JSONDecodeError as e:
        log.error(f"Erro ao decodificar JSON da mensagem ID: {message['MessageId']}")
        span.record_exception(e)
        span.set_status(Status(StatusCode.ERROR, "JSON inválido"))
        # Não deleta a mensagem, pode ser uma "poison pill"
    except ClientError as e:
        log.error(f"Erro do Boto3 (DynamoDB ou SQS) ao processar {message['MessageId']}: {e}")
        span.record_exception(e)
        span.set_status(Status(StatusCode.ERROR, "erro da AWS"))
        # Não deleta a mensagem, tenta novamente
    except Exception as e:
        log.error(f"Erro inesperado ao processar {message['MessageId']}: {e}")
        span.record_exception(e)
        span.set_status(Status(StatusCode.ERROR, str(e)))
        # Não deleta a mensagem, tenta novamente


def sqs_worker_loop():
    """ Loop principal do worker que ouve a fila SQS """
    log.info("Iniciando o worker SQS...")
    while True:
        try:
            # Long-polling: espera até 20s por mensagens. MessageAttributeNames
            # traz o `traceparent` gravado pelo evaluation-service. A chamada
            # roda sem instrumentação: um span a cada 20 s de fila vazia seria
            # só ruído no APM; o que importa é o span de processamento.
            with suppress_instrumentation():
                response = sqs_client.receive_message(
                    QueueUrl=SQS_QUEUE_URL,
                    MaxNumberOfMessages=10,  # Processa em lotes de até 10
                    WaitTimeSeconds=20,
                    MessageAttributeNames=["All"],
                )

            messages = response.get('Messages', [])
            if not messages:
                # Nenhuma mensagem, continua o loop
                continue

            log.info(f"Recebidas {len(messages)} mensagens.")

            for message in messages:
                process_message(message)

        except ClientError as e:
            log.error(f"Erro do Boto3 no loop principal do SQS: {e}")
            time.sleep(10)  # Pausa antes de tentar novamente
        except Exception as e:
            log.error(f"Erro inesperado no loop principal do SQS: {e}")
            time.sleep(10)

# --- Servidor Flask (Apenas para Health Check) ---


app = Flask(__name__)


@app.route('/health')
def health():
    # Uma verificação de saúde real poderia checar a conexão com o DynamoDB/SQS
    return jsonify({"status": "ok"})


# --- Inicialização ---
def start_worker():
    """ Inicia o worker SQS em uma thread separada """
    worker_thread = threading.Thread(target=sqs_worker_loop, daemon=True)
    worker_thread.start()


# Inicia o worker SQS em uma thread de background
# Isso garante que ele inicie tanto com 'flask run' quanto com 'gunicorn'
start_worker()

if __name__ == '__main__':
    port = int(os.getenv("PORT", 8005))
    app.run(host='0.0.0.0', port=port, debug=False)

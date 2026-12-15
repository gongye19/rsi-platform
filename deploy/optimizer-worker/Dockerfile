FROM python@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken OPENBLAS_NUM_THREADS=1
COPY requirements.txt /opt/rsi/requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: --no-deps -r /opt/rsi/requirements.txt \
    && pip check \
    && python -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")' \
    && chmod -R a+rX /opt/tiktoken

"""Private stdio relay for WSL loopback-only SGLang service.
Protocol: u64 little-endian byte length + payload. No HTTP listener.
Probe mode echoes byte count for a synthetic connectivity check (no inference).
"""
import io,json,struct,sys
MAX_FRAME=64*1024*1024

def read_frame(stream):
    h=stream.read(8)
    if not h:return None
    if len(h)!=8:raise EOFError("incomplete frame header")
    n=struct.unpack("<Q",h)[0]
    if n>MAX_FRAME:raise ValueError("frame too large")
    payload=stream.read(n)
    if len(payload)!=n:raise EOFError("incomplete frame")
    return payload

def write_frame(stream,payload):
    if len(payload)>MAX_FRAME:raise ValueError("frame too large")
    stream.write(struct.pack("<Q",len(payload)));stream.write(payload);stream.flush()

def main(probe=False):
    i,o=sys.stdin.buffer,sys.stdout.buffer
    client=None
    if not probe:
        import httpx
        from accel_backend import transcribe_wav,_health
        client=httpx.Client(timeout=900,trust_env=False,follow_redirects=False)
    try:
        write_frame(o,b'{"ready":true}')
        while (wav:=read_frame(i)) is not None:
            try:
                result={"probe_received_bytes":len(wav)} if probe else (_health(client) if not wav else transcribe_wav(wav,client=client))
            except Exception as e:
                result={"relay_error":type(e).__name__}
            write_frame(o,json.dumps(result,ensure_ascii=False).encode("utf-8"))
    finally:
        if client:client.close()

if __name__=="__main__":main("--probe" in sys.argv)

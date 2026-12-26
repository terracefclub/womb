"""Synthetic visitors for the demonstration: PEOPLE threads read public pages of every service for SECONDS.

    load.py CA_FILE SECONDS PEOPLE

Prints one JSON object: requests, failures by service, and the 95th percentile of the response time. GET only.
"""
import http.client
import json
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

PAGES = {
    "website": ["https://web.terrace.invalid/", "https://web.terrace.invalid/events/"],
    "cms": ["https://cms.terrace.invalid/admin/login"],
    "identity": ["https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration", "https://identity.terrace.invalid/realms/terrace/account/"],
    "documents": ["https://documents.terrace.invalid/signin"],
    "windmill": ["https://windmill.terrace.invalid/api/version", "https://windmill.terrace.invalid/user/login"],
    "vault": ["https://vault.terrace.invalid/", "https://vault.terrace.invalid/api/config"],
}


def visit(context, stop, seconds, failures, lock):
    pages = [(service, url) for service, urls in PAGES.items() for url in urls]
    while time.monotonic() < stop:
        for service, url in pages:
            started = time.monotonic()
            problem = None
            try:
                with urllib.request.urlopen(url, timeout=30, context=context) as response:
                    response.read()
            except urllib.error.HTTPError as error:
                problem = str(error.code)
            except (OSError, http.client.HTTPException) as error:
                problem = type(error).__name__
            with lock:
                seconds.append(time.monotonic() - started)
                if problem:
                    failures[f"{service} {problem}"] = failures.get(f"{service} {problem}", 0) + 1
            time.sleep(0.2)


def main(ca, duration, people):
    context = ssl.create_default_context(cafile=ca)
    stop, seconds, failures, lock = time.monotonic() + int(duration), [], {}, threading.Lock()
    threads = [threading.Thread(target=visit, args=(context, stop, seconds, failures, lock)) for _ in range(int(people))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    seconds.sort()
    print(json.dumps({"people": int(people), "requests": len(seconds), "failures": failures, "p95Seconds": round(seconds[int(len(seconds) * 0.95)], 2)}))


if __name__ == "__main__":
    main(*sys.argv[1:])

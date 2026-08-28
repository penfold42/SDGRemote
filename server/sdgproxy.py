#!/usr/bin/env python3

import socket
import signal
import sys
import os
import time
import functools
import pyvisa
import base64
import asyncio
import email.utils
import json
import logging
import mimetypes
import websockets
from http import HTTPStatus
from urllib.parse import unquote
from websockets.datastructures import Headers
from websockets.http11 import Response

# List of target devices.
# Only tested with TCP sockets at present
devices = {
    # Label pyVISA path
    "siggen.home": 'TCPIP0::siggen.home::5025::SOCKET',
    "pi4-nc": 'TCPIP0::pi4.home::5025::SOCKET',
    "SDG1032X": 'TCPIP0::192.168.30.165::5025::SOCKET',
}

# put your default here - must be in devices list above
currentDevice = "SDG1032X"

# web server configuration
listenOn = ""
# listenOn = "127.0.0.1"
listenPort = 6789

##########################################################
#### Code starts here
MIME_TYPES = {
    "html": "text/html",
    "js": "text/javascript",
    "css": "text/css",
    "ico": "image/x-icon"
}

rm = pyvisa.ResourceManager()

USERS = set()

cachedReplies = {}
cachedTime = {}
cachedHitCount = {}


async def crapWebServer(server_root, connection, request):
    """Serves a file when doing a GET request with a valid path.

    This is the process_request hook of the current websockets asyncio
    implementation. It's called as process_request(connection, request);
    returning None lets the WebSocket handshake proceed, returning a
    Response sends an HTTP reply instead.
    """

    # Let websockets perform the handshake for WebSocket upgrade requests
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None

    # request.method only exists in websockets >= 16. Older versions parse
    # GET only (anything else is rejected before we are called) and expose
    # just request.path and request.headers.
    method = getattr(request, "method", "GET")

    path = unquote(request.path)
    path = path.split('?', 1)[0]

    if path == '/':
        path = '/index.html'

    # Derive full system path
    full_path = os.path.realpath(os.path.join(server_root, path.lstrip('/')))

    try:
        inside_root = (
            os.path.commonpath((os.path.realpath(server_root), full_path))
            == os.path.realpath(server_root)
        )
    except ValueError:
        inside_root = False

    # Validate the request
    if method not in ("GET", "HEAD"):
        logging.warning("HTTP %s %s 405 METHOD NOT ALLOWED", method, path)
        return connection.respond(
            HTTPStatus.METHOD_NOT_ALLOWED, '405 METHOD NOT ALLOWED\n'
        )

    if not inside_root or not os.path.isfile(full_path):
        logging.warning("HTTP %s %s 404 NOT FOUND", method, path)
        return connection.respond(HTTPStatus.NOT_FOUND, '404 NOT FOUND\n')

    # Guess file content type
    extension = full_path.rsplit('.', 1)[-1].lower()
    mime_type = (
        MIME_TYPES.get(extension)
        or mimetypes.guess_type(full_path)[0]
        or "application/octet-stream"
    )

    # Read the whole file into memory and send it out (headers only for HEAD)
    size = os.path.getsize(full_path)
    body = b''
    if method == "GET":
        with open(full_path, 'rb') as f:
            body = f.read()

    logging.info("HTTP %s %s 200 OK", method, path)

    return Response(
        HTTPStatus.OK,
        HTTPStatus.OK.phrase,
        Headers(
            [
                ('Date', email.utils.formatdate(usegmt=True)),
                ('Connection', 'close'),
                ('Content-Type', mime_type),
                ('Content-Length', str(size)),
            ]
        ),
        body,
    )


def setDevice(key):
    if key in devices:
        global inst, currentDevice
        # : inst.close()
        currentDevice = key
        inst = rm.open_resource(
            devices[currentDevice],
            timeout=1000,
            chunk_size=24 * 1024 * 1024
        )
        inst.read_termination = '\n'
        inst.write_termination = '\n'

        cachedTime.clear()
        return True
    else:
        logging.error("unknown device " + key)
        logging.error("I know of:")
        for d in devices:
            logging.error(d + ": \t" + devices[d])
        return False


def users_event():
    return json.dumps({"type": "users", "count": len(USERS)})


def ledHack_event(event):
    return json.dumps({"type": "ledHack", "value": event["argument"]})


def wsError(msg):
    logging.error(msg)
    return json.dumps({"type": "error", "value": msg})


def getDevices_event():
    jsondata = {}
    jsondata['type'] = 'getDevices'
    jsondata['currentDevice'] = currentDevice
    jsondata['value'] = devices
    # print(json.dumps(jsondata, indent=4))
    return json.dumps(jsondata)


def scpi_visa(event):
    action = event["action"]
    param = event["argument"]
    updateResponse = event["updateResponse"]

    ageLimit = time.time() - 0.5

    msgType = ""
    data = ""
    results = []
    t = 0
    if action == "scpiQuery":
        params = param.split('\n')
        for x in params:
            if x == "rosc?":
                print(time.time())
                print(cachedHitCount)

            if len(x):
                key = x
                if (key in cachedTime) and (cachedTime[key] > ageLimit):
                    reply = cachedReplies[key]
                    if key in cachedHitCount:
                        cachedHitCount[key] += 1
                    else:
                        cachedHitCount[key] = 1
                else:
                    reply = inst.query(x)
                    cachedReplies[key] = reply
                    cachedTime[key] = time.time()
                results.append(reply)

        data = "\n".join(results)
        msgType = "scpi"

    elif action == "scdp":
        key = "scdp"
        if (key in cachedTime) and (cachedTime[key] > ageLimit):
            data = cachedReplies[key]
            if key in cachedHitCount:
                cachedHitCount[key] += 1
            else:
                cachedHitCount[key] = 1
        else:
            t = time.time()
            inst.write(param)
            data = base64.b64encode(inst.read_raw()).decode()
            t = time.time() - t
            cachedReplies[key] = data
            cachedTime[key] = time.time()

        msgType = "scdp"

    elif action == "scpiCmd":
        inst.write(param)
        msgType = "scpi"
        cachedTime.clear()

    else:
        msgType = "error"
        data = "unknown action"

    return json.dumps({
        "type": msgType,
        "value": data,
        "updateResponse": updateResponse,
        "currentDevice": currentDevice,
        "time": int(t * 1000)
    })


async def sdgproxy(websocket):
    global USERS
    try:
        # Register user
        USERS.add(websocket)
        websockets.broadcast(USERS, users_event())

        async for message in websocket:
            event = json.loads(message)

            action = event["action"]
            if action in ("scpiCmd", "scpiQuery", "scdp"):
                try:
                    visa = scpi_visa(event)
                    if event["updateResponse"]:
                        await websocket.send(visa)
                    else:
                        websockets.broadcast(USERS, visa)
                except Exception as e:
                    await websocket.send(wsError("VISA: " + str(e)))

            elif action == "getDevices":
                websockets.broadcast(USERS, getDevices_event())

            elif action == "setDevice":
                if setDevice(event["argument"]):
                    websockets.broadcast(USERS, getDevices_event())

            elif action == "ledHack":
                websockets.broadcast(USERS, ledHack_event(event))

            else:
                logging.error("unsupported event: %s", event)

    except Exception as e:
        logging.error("WS exception: " + str(e))

    finally:
        # Unregister user
        USERS.remove(websocket)
        websockets.broadcast(USERS, users_event())


blah = ""


def signal_handler(sig, frame):
    print("got Ctrl-C, closing")
    inst.close()
    rm.close()
    sys.exit(0)


async def main():
    setDevice(currentDevice)
    serverRoot = os.path.join(os.getcwd(), "html")
    print("Serving html content from " + serverRoot)
    myHost = listenOn
    if (myHost == "") or (myHost == "0.0.0.0") or (myHost == "::"):
        myHost = socket.gethostname()

    print("Point your web browser to:")
    print(f'http://{myHost}:{listenPort}/')

    handler = functools.partial(crapWebServer, serverRoot)
    async with websockets.serve(
        sdgproxy,
        listenOn,
        listenPort,
        process_request=handler,
    ):
        await asyncio.Future()  # run forever


if __name__ == "__main__":
    if not sys.version_info >= (3, 8):
        print("Python3 version >= 3.8 is required")
        exit(-1)

    logging.basicConfig(level=logging.INFO)
    signal.signal(signal.SIGINT, signal_handler)
    try:
        asyncio.run(main())
    except Exception as e:
        print("main() exception: ", end="")
        print(str(e))
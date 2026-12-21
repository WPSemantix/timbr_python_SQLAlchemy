#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.
#
# Derived from thrift.transport.THttpClient (Apache Thrift).
"""HTTP(S) transport used by pytimbr_sqla.

Extends the installed ``thrift.transport.THttpClient.THttpClient`` instead of
replacing thrift's own module, so the rest of the installed thrift (protocols,
transports, URL/proxy/TLS configuration) is used as is.

Differences from the upstream transport:
- ``cafile`` can be used without a client certificate (thrift's own
  constructor raises TypeError in that case); ``key_file`` without
  ``cert_file`` raises ValueError.
- ``open()`` connects immediately and raises ``TTransportException(NOT_OPEN)``
  when the connection fails.
- Through an HTTP proxy, plain-HTTP requests go to the proxy in absolute-URI
  form instead of a CONNECT tunnel, so ``Proxy-Authorization`` reaches only the
  proxy. HTTPS still uses a CONNECT tunnel, with the credentials only in the
  CONNECT request. A proxy URL with a username but no password works;
  thrift's own parser raises TypeError.
- ``flush()`` keeps the HTTP connection open between requests (keep-alive)
  instead of reconnecting for every request.
- ``close()`` is safe to call when no connection is open, e.g. after a
  failed ``open()``.
"""

import base64
from io import BytesIO
import http.client
import logging
import os
import ssl
import sys
import urllib.parse

import thrift.transport.THttpClient
from thrift.transport.TTransport import TTransportException

_LOGGER = logging.getLogger(__name__)


# The class deliberately has the same name as its base class: Python mangles
# private attributes (self.__http, self.__wbuf, ...) with the class name, so
# using the same name lets these overrides use the base class's private state.
class THttpClient(thrift.transport.THttpClient.THttpClient):
    """Thrift HTTP(S) transport with eager connect and keep-alive."""

    def __init__(self, uri_or_host, port=None, path=None, cafile=None, cert_file=None,
                 key_file=None, ssl_context=None):
        # thrift's __init__ calls load_cert_chain(cert_file, key_file) whenever cafile,
        # cert_file or key_file is given, so cafile alone (verify the server against a
        # custom CA, no client certificate) raises TypeError. Build the context here,
        # loading a client certificate only when one is given, and pass it on as
        # ssl_context.
        if (cafile or cert_file or key_file) and ssl_context is None and port is None \
                and urllib.parse.urlparse(uri_or_host).scheme == 'https':
            if key_file and not cert_file:
                raise ValueError("key_file requires cert_file")
            ssl_context = ssl.create_default_context(cafile=cafile)
            if cert_file:
                ssl_context.load_cert_chain(certfile=cert_file, keyfile=key_file)
            cafile = cert_file = key_file = None
        super().__init__(uri_or_host, port=port, path=path, cafile=cafile,
                         cert_file=cert_file, key_file=key_file, ssl_context=ssl_context)

    @staticmethod
    def basic_proxy_auth_header(proxy):
        """Build the Basic Proxy-Authorization value from the proxy URL's credentials.

        thrift's version unquotes the password unconditionally, so a proxy URL
        with a username but no password raises TypeError.
        Here a missing password counts as an empty one, and the base64 result is
        always decoded to text, whatever the installed thrift version does.
        """
        if proxy is None or not proxy.username:
            return None
        credentials = "%s:%s" % (urllib.parse.unquote(proxy.username),
                                 urllib.parse.unquote(proxy.password or ""))
        return "Basic " + base64.b64encode(credentials.encode()).decode("ascii")

    def open(self):
        """Open the HTTP transport and connect to the server."""
        if self.scheme == 'https':
            # self.context already holds the TLS setup: the ssl_context passed in, or
            # the one __init__ built from cafile/cert_file/key_file (cert_file and
            # key_file = mutual TLS). Same as thrift's own open().
            self.__http = http.client.HTTPSConnection(self.host, self.port,
                                                      timeout=self.__timeout,
                                                      context=self.context)
            if self.using_proxy():
                # HTTPS through a proxy: CONNECT tunnel to the real host. Proxy
                # credentials go only in the CONNECT request, never through the tunnel.
                tunnel_headers = {"Proxy-Authorization": self.proxy_auth} if self.proxy_auth else None
                self.__http.set_tunnel(self.realhost, self.realport, tunnel_headers)
        else:
            # HTTP, directly or through a proxy. Through a proxy, flush() sends the
            # request in absolute-URI form with Proxy-Authorization, so the proxy
            # (not the timbr server) receives the credentials. No CONNECT tunnel here:
            # tunnelling would forward Proxy-Authorization to the timbr server.
            self.__http = http.client.HTTPConnection(self.host, self.port,
                                                     timeout=self.__timeout)
        try:
            self.__http.connect()
        except (http.client.HTTPException, OSError) as e:
            # OSError covers socket errors, DNS errors and TLS errors.
            _LOGGER.warning('Connect failed: %s', str(e), exc_info=True)
            self.__http = None
            raise TTransportException(type=TTransportException.NOT_OPEN, message=str(e))

    def close(self):
        # Safe after a failed open(): callers (e.g. hive.Connection) call close()
        # in their error handling, which must not hide the original error.
        if self.__http is not None:
            self.__http.close()
        self.__http = None
        self.__http_response = None

    def flush(self):
        # Keep-alive: close only the previous response and reuse the connection.
        if self.__http_response is not None:
            self.__http_response.close()
            self.__http_response = None

        if not self.isOpen():
            self.open()

        # Pull data out of buffer
        data = self.__wbuf.getvalue()
        self.__wbuf = BytesIO()

        # HTTP request
        if self.using_proxy() and self.scheme == "http":
            # need full URL of real host for HTTP proxy here (HTTPS uses CONNECT tunnel)
            self.__http.putrequest('POST', "http://%s:%s%s" %
                                   (self.realhost, self.realport, self.path))
        else:
            self.__http.putrequest('POST', self.path)

        # Write headers
        self.__http.putheader('Content-Type', 'application/x-thrift')
        self.__http.putheader('Content-Length', str(len(data)))
        if self.using_proxy() and self.scheme == "http" and self.proxy_auth is not None:
            self.__http.putheader("Proxy-Authorization", self.proxy_auth)

        if not self.__custom_headers or 'User-Agent' not in self.__custom_headers:
            user_agent = 'Python/THttpClient'
            script = os.path.basename(sys.argv[0])
            if script:
                user_agent = '%s (%s)' % (user_agent, urllib.parse.quote(script))
            self.__http.putheader('User-Agent', user_agent)

        if self.__custom_headers:
            for key, val in self.__custom_headers.items():
                self.__http.putheader(key, val)

        # Saves the cookie sent by the server in the previous response.
        # HTTPConnection.putheader can only be called after a request has been
        # started, and before it's been sent.
        if self.headers and 'Set-Cookie' in self.headers:
            self.__http.putheader('Cookie', self.headers['Set-Cookie'])

        self.__http.endheaders()

        # Write payload
        self.__http.send(data)

        # Get reply to flush the request
        self.__http_response = self.__http.getresponse()
        self.code = self.__http_response.status
        self.message = self.__http_response.reason
        self.headers = self.__http_response.msg

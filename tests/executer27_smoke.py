# coding: utf-8
"""Run with the packaged executer27, not a source Python interpreter.

Usage: OBD_INSTALL_PRE=<package-root> <executer> tests/executer27_smoke.py \
           "argument with spaces" --test=value
Keep this test outside the frozen binary so missing dynamic imports fail.
"""
from __future__ import print_function

import sys

assert getattr(sys, 'frozen', False), 'use the packaged executer27 binary'
assert sys.version_info[:2] == (2, 7)
assert sys.argv[1:] == ['argument with spaces', '--test=value'], sys.argv[1:]

# Import the external dependency first to exercise its real authentication chain.
import mysql.connector
from mysql.connector.authentication import MySQLNativePasswordAuthPlugin

import hashlib
import hmac
import uuid

assert hmac.__file__.startswith(sys._MEIPASS), hmac.__file__
assert uuid.__file__.startswith(sys._MEIPASS), uuid.__file__
assert uuid.uuid4().version == 4

assert hmac.new(b'\x0b' * 20, b'Hi There', hashlib.sha256).hexdigest() == (
    'b0344c61d8db38535ca8afceaf0bf12b'
    '881dc200c9833da726e9376c2e32cff7')
assert hmac.new(b'\x0b' * 20, b'Hi There', hashlib.sha1).hexdigest() == (
    'b617318655057264e28bc0b6fb378c8ef146be00')

response = MySQLNativePasswordAuthPlugin(
    auth_data=b'01234567890123456789', password='test-only-password'
).auth_response()
# Independent fixed expected response for this deterministic test challenge.
assert response.encode('hex') == 'd9d7b6f787df238f4c95f10798147af3a8fb9b14', response.encode('hex')
assert mysql.connector.MySQLConnection().is_connected() is False
print('PASS: frozen Python 2.7, connector %s, HMAC vectors, authentication, argv' % mysql.connector.__version__)

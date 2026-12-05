"""
WSGI config for djangoconfig project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.1/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'djangoconfig.settings')

django_application = get_wsgi_application()

# /mcp goes to the MCP server (imported after Django setup); see artsearch/mcp_server.py
from artsearch.mcp_server import mcp_router  # noqa: E402

application = mcp_router(django_application)

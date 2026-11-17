from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpResponseRedirect
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import tenancy
from apps.core.errors import Conflict
from apps.core.throttling import PublicThrottle
from apps.oauth import swiggy
from apps.oauth.models import SwiggyConnection


class SwiggyConnectionView(APIView):
    """GET /api/swiggy/connection: is the signed-in person's Swiggy connected?
    POST: start connecting, answers `{url}` to send them to Swiggy.
    DELETE: disconnect."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        tenancy.activate(request.user.org_id, request.user.id)

    def get(self, request):
        connection = SwiggyConnection.objects.filter(user=request.user).first()
        return Response(
            {
                "available": swiggy.configured(),
                "connected": connection is not None,
                "since": connection.created_at if connection else None,
            }
        )

    def post(self, request):
        return Response({"url": swiggy.begin(request.user)})

    def delete(self, request):
        swiggy.disconnect(request.user)
        return Response(status=204)


class SwiggyCallbackView(APIView):
    """GET /api/swiggy/callback: where Swiggy sends the host back (the redirect URI we
    gave Swiggy). It is a browser redirect, so there is no sign-in header; the one-time
    `state` we made when the host started is what says who it is. Always ends by sending
    the browser back to the web app, which shows a message."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [PublicThrottle]
    throttle_scope = "oauth_authorize"

    def get(self, request):
        q = request.query_params
        outcome = {"swiggy": "connected"}
        if q.get("error"):
            outcome = {
                "swiggy": "declined",
                "message": "You didn't allow Tiffmate to use your Swiggy account.",
            }
        else:
            try:
                swiggy.finish(q.get("state", ""), q.get("code", ""))
            except (Conflict, swiggy.NotSetUp) as error:
                outcome = {"swiggy": "failed", "message": str(error.detail)}
        base = settings.APP_URL.rstrip("/")
        return HttpResponseRedirect(f"{base}/#/account?{urlencode(outcome)}")

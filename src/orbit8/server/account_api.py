"""Sign-in and the profile page over HTTP (#155).

    POST   /auth/login            {username, password} -> {token, user}
    POST   /auth/logout           end this session
    POST   /auth/logout-all       end every session of mine, this one too
    GET    /auth/me               who I am: user, organization, role
    PATCH  /auth/me               display name, email, language
    POST   /auth/password         {current, new}; ends my other sessions
    GET    /auth/sessions         my live sessions
    DELETE /auth/sessions/{id}    end one of them

The token from /auth/login is sent back as `Authorization: Bearer …`. It
is shown once; the server keeps only its hash. A bearer header rather
than a cookie because the web app (Vercel) and this API (Fly) are
different sites: a cookie between them is a third-party cookie, which
browsers increasingly drop, and would need CSRF protection besides.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from .accounts import AccountError, Principal
from .auth import Authenticator, client_ip


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    username: str
    display_name: str = ""
    email: str = ""
    ui_language: str = ""
    tenant_id: str
    tenant_name: str = ""
    #: operator | client | contractor
    tenant_kind: str = "client"
    role: str
    created_at: Optional[str] = None
    last_login_at: Optional[str] = None
    password_changed_at: Optional[str] = None


class OrgOut(BaseModel):
    id: str
    name: str
    #: operator | client | contractor
    kind: str


class LoginOut(BaseModel):
    token: str
    expires_at: str
    user: UserOut


class ProfileIn(BaseModel):
    display_name: Optional[str] = Field(None, max_length=80)
    email: Optional[str] = Field(None, max_length=254)
    ui_language: Optional[str] = Field(None, max_length=16)


class PasswordIn(BaseModel):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=1, max_length=256)


class SessionOut(BaseModel):
    id: str
    created_at: str
    last_seen_at: str
    expires_at: str
    user_agent: str = ""
    ip: str = ""
    current: bool = False


def register(app, auth: Authenticator, require_principal) -> None:

    def accounts():
        if not auth.enabled:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "accounts are off: this agent runs without sign-in")
        return auth.store

    def signed_in(principal: Principal = Depends(require_principal)
                  ) -> Principal:
        accounts()
        return principal

    def user_out(username: str) -> UserOut:
        store = accounts()
        user = store.user(username)
        if user is None:                          # deleted under us
            raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                                "not authenticated")
        tenant = store.tenant(user["tenant_id"]) or {}
        fields = {k: user.get(k) for k in UserOut.model_fields if k in user}
        # The effective role: a contractor is never a lead.
        fields["role"] = store.role_of(username) or user["role"]
        return UserOut(**fields, tenant_name=tenant.get("name", ""),
                       tenant_kind=tenant.get("kind", "client"))

    @app.get("/orgs", response_model=List[OrgOut])
    def organizations(principal: Principal = Depends(require_principal)
                      ) -> List[OrgOut]:
        """The organizations the caller may file projects under: every one
        for the operator (to pick a project's client), only their own for
        anyone else."""
        if not auth.enabled:
            return [OrgOut(id=principal.tenant_id, name="Default",
                           kind="operator")]
        rows = auth.store.tenants()
        return [OrgOut(id=t["id"], name=t["name"], kind=t["kind"])
                for t in rows
                if principal.is_operator or t["id"] == principal.tenant_id]

    @app.post("/auth/login", response_model=LoginOut)
    def login(body: LoginIn, request: Request) -> LoginOut:
        store = accounts()
        user = auth.check_password(request, body.username.strip(),
                                   body.password)
        if user is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                                "incorrect username or password")
        token, session = store.create_session(
            user["username"],
            user_agent=request.headers.get("user-agent", ""),
            ip=client_ip(request))
        return LoginOut(token=token, expires_at=session["expires_at"],
                        user=user_out(user["username"]))

    @app.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
    def logout(principal: Principal = Depends(signed_in)) -> None:
        if principal.session_id:          # Basic auth has no session to end
            accounts().revoke(principal.username, principal.session_id)

    @app.post("/auth/logout-all")
    def logout_all(principal: Principal = Depends(signed_in)) -> dict:
        return {"ended": accounts().revoke_all(principal.username)}

    @app.get("/auth/me", response_model=UserOut)
    def me(principal: Principal = Depends(signed_in)) -> UserOut:
        return user_out(principal.username)

    @app.patch("/auth/me", response_model=UserOut)
    def update_me(body: ProfileIn,
                  principal: Principal = Depends(signed_in)) -> UserOut:
        try:
            accounts().update_profile(principal.username,
                                      display_name=body.display_name,
                                      email=body.email,
                                      ui_language=body.ui_language)
        except AccountError as err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(err))
        return user_out(principal.username)

    @app.post("/auth/password", status_code=status.HTTP_204_NO_CONTENT)
    def change_password(body: PasswordIn, request: Request,
                        principal: Principal = Depends(signed_in)) -> None:
        # The current password is checked like a login: throttled, so this
        # is not a way around the sign-in brake for a stolen session.
        if auth.check_password(request, principal.username,
                               body.current) is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "the current password is wrong")
        try:
            accounts().change_password(principal.username, body.current,
                                       body.new,
                                       keep_session=principal.session_id)
        except AccountError as err:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(err))

    @app.get("/auth/sessions", response_model=List[SessionOut])
    def sessions(principal: Principal = Depends(signed_in)
                 ) -> List[SessionOut]:
        return [SessionOut(**s, current=s["id"] == principal.session_id)
                for s in accounts().sessions(principal.username)]

    @app.delete("/auth/sessions/{sid}", status_code=status.HTTP_204_NO_CONTENT)
    def end_session(sid: str,
                    principal: Principal = Depends(signed_in)) -> None:
        if not accounts().revoke(principal.username, sid):
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"no session {sid}")

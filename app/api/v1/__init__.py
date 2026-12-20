from fastapi import APIRouter

from app.api.v1 import auth, friends, invitations, users

router = APIRouter(prefix="/v1")
router.include_router(auth.router)
router.include_router(friends.router)
router.include_router(invitations.router)
router.include_router(users.router)

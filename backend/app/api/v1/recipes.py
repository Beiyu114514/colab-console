from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlmodel import Session

from app.api.v1.projects import project_to_out
from app.core.db import get_session
from app.core.security import require_admin, require_operator, require_viewer
from app.models.entities import User
from app.models.schemas import (
    RecipeCatalogOut,
    RecipeLaunchIn,
    RecipeLaunchOut,
    RecipeOut,
    RecipeSyncConfigIn,
    RecipeSyncResultOut,
    RecipeSyncStatusOut,
    RecipeSyncTriggerIn,
)
from app.services.recipes import (
    get_recipe_detail,
    get_recipe_sync_status,
    launch_recipe,
    list_recipes_catalog,
    sync_recipes_from_upstream,
    update_recipe_sync_config,
)

router = APIRouter(prefix="/api/v1", tags=["recipes"])


@router.get("/recipes", response_model=RecipeCatalogOut)
def list_recipes(
    category: Optional[str] = Query(default=None),
    launch_mode: Optional[str] = Query(default=None),
    kind: Optional[str] = Query(default=None),
    accelerator: Optional[str] = Query(default=None),
    featured: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> RecipeCatalogOut:
    return list_recipes_catalog(
        session,
        category=category,
        launch_mode=launch_mode,
        kind=kind,
        accelerator=accelerator,
        featured=featured,
        q=q,
    )


@router.get("/recipes/sync", response_model=RecipeSyncStatusOut)
def get_recipes_sync_status(
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> RecipeSyncStatusOut:
    return get_recipe_sync_status(session)


@router.post("/recipes/sync", response_model=RecipeSyncResultOut)
async def trigger_recipes_sync(
    body: RecipeSyncTriggerIn = RecipeSyncTriggerIn(),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> RecipeSyncResultOut:
    return await sync_recipes_from_upstream(session, trigger="manual", force=body.force)


@router.patch("/recipes/sync/config", response_model=RecipeSyncStatusOut)
async def patch_recipes_sync_config(
    body: RecipeSyncConfigIn,
    _user: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> RecipeSyncStatusOut:
    return await update_recipe_sync_config(session, body)


@router.get("/recipes/{recipe_id}", response_model=RecipeOut)
def get_recipe(
    recipe_id: str,
    _user: User = Depends(require_viewer),
    session: Session = Depends(get_session),
) -> RecipeOut:
    return get_recipe_detail(session, recipe_id)


@router.post("/recipes/{recipe_id}/launch", response_model=RecipeLaunchOut)
async def trigger_recipe_launch(
    recipe_id: str,
    body: RecipeLaunchIn = RecipeLaunchIn(),
    _user: User = Depends(require_operator),
    session: Session = Depends(get_session),
) -> RecipeLaunchOut:
    return await launch_recipe(session, recipe_id, body, project_to_out)

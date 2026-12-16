import re
from typing import Annotated

import fastapi
from fastapi import Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.responses import Response

from nsls2api.api.models.facility_model import FacilityName
from nsls2api.api.models.proposal_model import (
    LockedProposalsList,
    ProposalChangeResultsList,
    ProposalsToChangeList,
    SingleProposal,
)
from nsls2api.infrastructure import config
from nsls2api.infrastructure.security import (
    API_KEY_PREFIX,
    generate_api_key,
    get_api_key,
    revoke_api_key,
    validate_admin_role,
)
from nsls2api.models.apikeys import (
    ApiUser,
    ApiUserResponseModel,
    ApiUserRole,
    ApiUserType,
    RevokeApiKeyRequest,
    RevokeApiKeyResponse,
)
from nsls2api.services import beamline_service, facility_service, proposal_service

router = fastapi.APIRouter(
    dependencies=[Depends(validate_admin_role)], include_in_schema=True, tags=["admin"]
)


class NoEchoValidationRoute(APIRoute):
    """A route whose request validation errors never repeat what was sent.

    FastAPI's default 422 response includes each error's `input`: the body of a
    request that is not valid is sent back as it came. On a route that takes a
    part of an API key, a mistake could return a full key, so this keeps only
    where the problem is, a message and the error type.
    """

    def get_route_handler(self):
        original_handler = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original_handler(request)
            except RequestValidationError as error:
                return JSONResponse(
                    status_code=fastapi.status.HTTP_422_UNPROCESSABLE_ENTITY,
                    content={
                        "detail": [
                            {
                                "loc": list(detail["loc"]),
                                "msg": detail["msg"],
                                "type": detail["type"],
                            }
                            for detail in error.errors()
                        ]
                    },
                )

        return handler


revoke_router = fastapi.APIRouter(route_class=NoEchoValidationRoute)


@router.get("/admin/settings")
async def info(settings: Annotated[config.Settings, Depends(config.get_settings)]):
    return settings


@router.get("/admin/validate", response_model=str)
async def check_admin_validation(
    admin_user: Annotated[ApiUser, Depends(validate_admin_role)] = None,
):
    """
    :return: str - The username of the validated admin user.
    """

    if admin_user is None:
        raise HTTPException(
            status_code=fastapi.status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin API key",
        )

    return admin_user.username


@router.post("/admin/generate-api-key/{username}")
async def generate_user_apikey(username: str, usertype: ApiUserType = ApiUserType.user):
    """
    Generate an API key for a given username.

    :param username: The username for which to generate the API key.
    :param usertype: The type of API key to generate.
    :return: The generated API key.
    """
    return await generate_api_key(username, usertype=usertype)


@revoke_router.post("/admin/api-key/revoke")
async def revoke_user_apikey(
    body: RevokeApiKeyRequest,
    admin_user: Annotated[ApiUser, Depends(validate_admin_role)],
    api_key: Annotated[str, Depends(get_api_key)],
) -> RevokeApiKeyResponse:
    """
    Revoke one API key of a user, without issuing a new one.

    The key is named by its owner and the first eight characters after the
    `nsls2-api-` prefix (stored in plain text, and logged when a key is rotated).
    Send the characters in the body, never a full key. Revoking a key that is
    already revoked is not an error: the response says `already_revoked`. A body
    that is not valid gets a 422 that names the problem and never repeats the
    value. An admin cannot revoke the key that makes the request (409).

    :param body: The username and the first eight characters of the key.
    :return: The key that was revoked, and by whom.
    """
    if not re.fullmatch(r"[0-9a-f]{8}", body.first_eight):
        # Fixed message: it must not repeat what was sent, which may be a full key.
        raise HTTPException(
            status_code=fastapi.status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="first_eight must be exactly 8 lowercase hexadecimal characters",
        )

    prefix_length = len(API_KEY_PREFIX)
    own_first_eight = api_key[prefix_length : prefix_length + 8]
    if body.first_eight == own_first_eight and body.username == admin_user.username:
        raise HTTPException(
            status_code=fastapi.status.HTTP_409_CONFLICT,
            detail="An admin cannot revoke the key that makes this request",
        )

    try:
        revoked = await revoke_api_key(
            body.username, body.first_eight, revoked_by=admin_user.username
        )
    except LookupError:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail="No API key matches this username and first eight characters",
        ) from None

    return RevokeApiKeyResponse(
        username=body.username,
        first_eight=body.first_eight,
        revoked_by=admin_user.username,
        already_revoked=not revoked,
    )


@router.post("/admin/proposal/generate-test")
async def generate_fake_proposal(
    add_specific_user: str | None = None,
) -> SingleProposal | None:
    proposal = await proposal_service.generate_fake_test_proposal(
        FacilityName.nsls2, add_specific_user
    )

    if proposal is None:
        raise HTTPException(
            status_code=fastapi.status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate a fake test proposal",
        )

    return SingleProposal(proposal=proposal)


@router.put("/admin/user/{username}/role/{role}")
async def update_user_role(username: str, role: ApiUserRole) -> ApiUserResponseModel:
    """
    Update the role of a user.

    :param username: The username of the user to update.
    :param role: The new role for the user.
    :return: The updated user object.
    """
    user = await ApiUser.find_one(ApiUser.username == username)
    if user is None:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"User {username} not found",
        )

    user.role = role
    await user.save()

    response = ApiUserResponseModel(
        id=user.id,
        username=user.username,
        type=user.type,
        role=user.role,
        created_on=user.created_on,
        last_updated=user.last_updated,
    )

    return response


@router.put(
    "/admin/proposals/cycle/lock/{cycle_name}/{facility}",
    response_model=ProposalChangeResultsList,
)
async def lock_cycle(cycle_name: str, facility: str):
    cycle = await facility_service.cycle_exists(
        cycle_name=cycle_name, facility=facility
    )
    if not cycle:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"Cycle {cycle_name} not found",
        )
    page, page_size = 1, 100
    count = page_size
    proposals_to_change = []
    while count == page_size:
        proposals_at_cycle = await proposal_service.fetch_proposals(
            cycle=[cycle_name], facility=[facility], page=page, page_size=page_size
        )
        proposals_to_change.extend(
            [proposal.proposal_id for proposal in proposals_at_cycle]
        )
        count = len(proposals_at_cycle)
        page += 1

    proposal_list = ProposalsToChangeList(proposals_to_change=proposals_to_change)
    locked_info = await proposal_service.lock(proposal_list)
    return locked_info


@router.put(
    "/admin/proposals/cycle/unlock/{cycle_name}/{facility}",
    response_model=ProposalChangeResultsList,
)
async def unlock_cycle(cycle_name: str, facility: str):
    cycle = await facility_service.cycle_exists(
        cycle_name=cycle_name, facility=facility
    )
    if not cycle:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"Cycle {cycle_name} not found",
        )
    page, page_size = 1, 100
    count = page_size
    proposals_to_change = []
    while count == page_size:
        proposals_at_cycle = await proposal_service.fetch_proposals(
            cycle=[cycle_name], facility=[facility], page=page, page_size=page_size
        )
        proposals_to_change.extend(
            [proposal.proposal_id for proposal in proposals_at_cycle]
        )
        count = len(proposals_at_cycle)
        page += 1

    proposal_list = ProposalsToChangeList(proposals_to_change=proposals_to_change)
    unlocked_info = await proposal_service.unlock(proposal_list)
    return unlocked_info


@router.put(
    "/admin/proposals/beamline/unlock/{beamline_name}",
    response_model=ProposalChangeResultsList,
)
async def unlock_beamline(beamline_name: str):
    beamline = await beamline_service.beamline_by_name(beamline_name)
    if beamline is None:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"Beamline {beamline_name} not found",
        )
    page, page_size = 1, 100
    count = page_size
    proposals_to_change = []
    while count == page_size:
        proposals_at_beamline = await proposal_service.fetch_proposals(
            beamline=[beamline_name], page=page, page_size=page_size
        )
        proposals_to_change.extend(
            [proposal.proposal_id for proposal in proposals_at_beamline]
        )
        count = len(proposals_at_beamline)
        page += 1

    proposal_list = ProposalsToChangeList(proposals_to_change=proposals_to_change)
    unlocked_info = await proposal_service.unlock(proposal_list)
    return unlocked_info


@router.put(
    "/admin/proposals/beamline/lock/{beamline_name}",
    response_model=ProposalChangeResultsList,
)
async def lock_beamline(beamline_name: str):
    beamline = await beamline_service.beamline_by_name(beamline_name)
    if beamline is None:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"Beamline {beamline_name} not found",
        )
    page, page_size = 1, 100
    count = page_size
    proposals_to_change = []
    while count == page_size:
        proposals_at_beamline = await proposal_service.fetch_proposals(
            beamline=[beamline_name], page=page, page_size=page_size
        )
        proposals_to_change.extend(
            [proposal.proposal_id for proposal in proposals_at_beamline]
        )
        count = len(proposals_at_beamline)
        page += 1

    proposal_list = ProposalsToChangeList(proposals_to_change=proposals_to_change)
    locked_info = await proposal_service.lock(proposal_list)
    return locked_info


@router.put(
    "/admin/proposals/lock",
    response_model=ProposalChangeResultsList,
)
async def lock(proposal_list: ProposalsToChangeList, response: Response):
    unknown_proposals = [
        proposal
        for proposal in proposal_list.proposals_to_change
        if not await proposal_service.exists(proposal)
    ]
    if unknown_proposals:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"Proposals {unknown_proposals} not found. No action taken.",
        )
    locked_info = await proposal_service.lock(proposal_list)
    if locked_info.failed_proposals:
        response.status_code = fastapi.status.HTTP_422_UNPROCESSABLE_ENTITY
    return locked_info


@router.get("/admin/proposals/locked", response_model=LockedProposalsList)
async def gather_locked_proposals(
    facility: str,
    beamline: Annotated[list[str], Query()] = [],
    cycle: Annotated[list[str], Query()] = [],
    page_size: int = Query(10, ge=1, le=200),
    page: int = Query(1, ge=1),
):
    for beamline_name in beamline:
        beamline_info = await beamline_service.beamline_by_name(beamline_name)
        if beamline_info is None:
            raise HTTPException(
                status_code=fastapi.status.HTTP_404_NOT_FOUND,
                detail=f"Beamline {beamline_name} not found",
            )
    for cycle_name in cycle:
        if not await facility_service.cycle_exists(
            cycle_name=cycle_name, facility=facility
        ):
            raise HTTPException(
                status_code=fastapi.status.HTTP_404_NOT_FOUND,
                detail=f"Cycle {cycle_name} not found",
            )
    locked_proposals = await proposal_service.get_locked_proposals(
        cycles=cycle, beamlines=beamline, page=page, page_size=page_size
    )
    locked_proposals_list = locked_proposals.locked_proposals
    if locked_proposals_list is None:
        raise HTTPException(
            status_code=fastapi.status.HTTP_204_NO_CONTENT,
            detail="No locked proposals found",
        )
    return locked_proposals


@router.put(
    "/admin/proposals/unlock",
    response_model=ProposalChangeResultsList,
)
async def unlock(proposal_list: ProposalsToChangeList, response: Response):
    unknown_proposals = [
        proposal
        for proposal in proposal_list.proposals_to_change
        if not await proposal_service.exists(proposal)
    ]
    if unknown_proposals:
        raise HTTPException(
            status_code=fastapi.status.HTTP_404_NOT_FOUND,
            detail=f"Proposals {unknown_proposals} not found. No action taken.",
        )
    unlocked_info = await proposal_service.unlock(proposal_list)
    if unlocked_info.failed_proposals:
        response.status_code = fastapi.status.HTTP_422_UNPROCESSABLE_ENTITY
    return unlocked_info


# After every route of revoke_router is defined: include_router copies them now.
router.include_router(revoke_router)

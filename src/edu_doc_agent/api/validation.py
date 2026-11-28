from fastapi import HTTPException, status


def validate_session_id(session_id: str) -> str:
    if not session_id or not session_id.strip() or "\x00" in session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Некорректный идентификатор сессии.",
        )
    return session_id

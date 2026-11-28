from fastapi import HTTPException, status


def is_valid_session_id(session_id: str) -> bool:
    """Проверяет, что session_id безопасен для URL-сегментов и хранилища."""
    if not session_id or session_id != session_id.strip():
        return False
    if session_id in {".", ".."}:
        return False
    if "/" in session_id or "\\" in session_id:
        return False
    if any(ord(ch) < 32 or ch == "\x7f" for ch in session_id):
        return False
    return True


def validate_session_id(session_id: str) -> str:
    if not is_valid_session_id(session_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Некорректный идентификатор сессии.",
        )
    return session_id

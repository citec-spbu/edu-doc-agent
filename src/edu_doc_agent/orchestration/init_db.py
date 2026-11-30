"""Инициализация служебных таблиц LangGraph перед запуском воркеров."""

import asyncio

from edu_doc_agent.orchestration.session import connection_pool, setup_postgres


async def main() -> None:
    async with connection_pool() as pool:
        await setup_postgres(pool)


if __name__ == "__main__":
    asyncio.run(main())

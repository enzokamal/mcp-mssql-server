import asyncio
import logging
import os
import re
import pymssql
import uvicorn
from fastapi import FastAPI

from mcp.server import Server
from mcp.server.fastmcp import FastMCP
from mcp.types import Resource, Tool, TextContent
from pydantic import AnyUrl

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("mssql_mcp_server")


# --------------------------
# SAME: VALIDATION & HELPERS
# --------------------------

def validate_table_name(table_name: str) -> str:
    if not re.match(r'^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)?$', table_name):
        raise ValueError(f"Invalid table name: {table_name}")
    parts = table_name.split('.')
    if len(parts) == 2:
        return f"[{parts[0]}].[{parts[1]}]"
    return f"[{table_name}]"


def get_db_config():
    server = os.getenv("MSSQL_SERVER", "localhost")
    logger.info(f"MSSQL_SERVER env: {server}")

    config = {
        "server": server,
        "user": os.getenv("MSSQL_USER"),
        "password": os.getenv("MSSQL_PASSWORD"),
        "database": os.getenv("MSSQL_DATABASE"),
        "port": int(os.getenv("MSSQL_PORT", "1433")),
    }

    encrypt = os.getenv("MSSQL_ENCRYPT", "false")
    if encrypt.lower() == "true":
        config["server"] += ";Encrypt=yes;TrustServerCertificate=yes"

    if not config["user"] or not config["password"] or not config["database"]:
        raise ValueError("Missing DB config: MSSQL_USER, MSSQL_PASSWORD, MSSQL_DATABASE")

    return config


def get_command():
    return os.getenv("MSSQL_COMMAND", "execute_sql")


def is_select_query(query: str) -> bool:
    query_no_comments = re.sub(r'/\*.*?\*/', '', query, flags=re.DOTALL)
    query_no_comments = "\n".join(line.split("--")[0] for line in query_no_comments.splitlines())
    first = query_no_comments.strip().split()[0].upper()
    return first == "SELECT"


# --------------------------
#   MCP SERVER DEFINITION
# --------------------------

app = Server("mssql_mcp_server")


@app.list_resources()
async def list_resources() -> list[Resource]:
    config = get_db_config()
    try:
        conn = pymssql.connect(**config)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT TABLE_NAME 
            FROM INFORMATION_SCHEMA.TABLES 
            WHERE TABLE_TYPE = 'BASE TABLE'
        """)
        tables = cursor.fetchall()
        resources = [
            Resource(
                uri=f"mssql://{t[0]}/data",
                name=f"Table: {t[0]}",
                mimeType="text/plain",
                description=f"Data in table: {t[0]}"
            ) for t in tables
        ]
        cursor.close()
        conn.close()
        return resources
    except Exception as e:
        logger.error(f"Failed list resources: {e}")
        return []


@app.read_resource()
async def read_resource(uri: AnyUrl) -> str:
    config = get_db_config()
    name = str(uri)[8:].split("/")[0]
    safe = validate_table_name(name)

    try:
        conn = pymssql.connect(**config)
        cursor = conn.cursor()
        cursor.execute(f"SELECT TOP 100 * FROM {safe}")
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return "\n".join([",".join(columns)] + [",".join(map(str, r)) for r in rows])
    except Exception as e:
        raise RuntimeError(f"DB error: {e}")


@app.list_tools()
async def list_tools() -> list[Tool]:
    cmd = get_command()
    return [
        Tool(
            name=cmd,
            description="Execute SQL query",
            inputSchema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"]
            }
        )
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    config = get_db_config()
    cmd = get_command()

    if name != cmd:
        raise ValueError(f"Unknown tool: {name}")

    query = arguments["query"]

    try:
        conn = pymssql.connect(**config)
        cursor = conn.cursor()
        cursor.execute(query)

        if is_select_query(query):
            cols = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
            result = [",".join(map(str, r)) for r in rows]
            cursor.close()
            conn.close()
            return [TextContent(type="text", text="\n".join([",".join(cols)] + result))]

        conn.commit()
        affected = cursor.rowcount
        cursor.close()
        conn.close()
        return [TextContent(type="text", text=f"Success. Rows affected: {affected}")]

    except Exception as e:
        return [TextContent(type="text", text=f"Error: {e}")]


# --------------------------
#      RUNTIME MODES
# --------------------------

async def run_stdio():
    """VS Code / Cline mode"""
    from mcp.server.stdio import stdio_server
    logger.info("Running in STDIO MCP MODE")

    async with stdio_server() as (rs, ws):
        await app.run(rs, ws, app.create_initialization_options())


def run_http():
    """HTTP MCP mode"""
    logger.info("Running in HTTP MCP MODE on port 8000")

    # Create FastMCP instance
    #mcp = FastMCP("mssql_mcp_server")
    mcp = FastMCP(
        "mssql_mcp_server",
        host="0.0.0.0",
        port=8000
    ) 
    # # Register resources
    @mcp.resource("mssql://{table_name}/data")
    async def get_table_data(table_name: str) -> str:
        config = get_db_config()
        safe = validate_table_name(table_name)
        try:
            conn = pymssql.connect(**config)
            cursor = conn.cursor()
            cursor.execute(f"SELECT TOP 100 * FROM {safe}")
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
            cursor.close()
            conn.close()
            return "\n".join([",".join(columns)] + [",".join(map(str, r)) for r in rows])
        except Exception as e:
            raise RuntimeError(f"DB error: {e}")
    
    # Register tool
    @mcp.tool()
    async def execute_sql(query: str) -> str:
        """Execute SQL query"""
        config = get_db_config()
        try:
            conn = pymssql.connect(**config)
            cursor = conn.cursor()
            cursor.execute(query)

            if is_select_query(query):
                cols = [desc[0] for desc in cursor.description]
                rows = cursor.fetchall()
                result = [",".join(map(str, r)) for r in rows]
                cursor.close()
                conn.close()
                return "\n".join([",".join(cols)] + result)

            conn.commit()
            affected = cursor.rowcount
            cursor.close()
            conn.close()
            return f"Success. Rows affected: {affected}"
        except Exception as e:
            return f"Error: {e}"
    
    # Run server - FastMCP handles this internally
   # mcp.run(transport="sse")
    mcp.run(transport="streamable-http")
    #mcp.run(host="0.0.0.0", port=8000, transport="streamable-http")





# --------------------------
#        ENTRY POINT
# --------------------------

if __name__ == "__main__":
    mode = os.getenv("MODE", "stdio").lower()

    if mode == "http":
        run_http()
    else:
        asyncio.run(run_stdio())
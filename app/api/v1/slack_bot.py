import os
import json
import pandas as pd
import io
from datetime import datetime
from typing import Dict, Any, Optional
import uuid
import tempfile

from slack_bolt import App
from slack_bolt.adapter.fastapi import SlackRequestHandler
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
import uvicorn

from app.models.database import db_manager
from app.services.llm_service import llm_service
from app.core.config import settings

slack_app = App(
    token=settings.slack_bot_token,
    signing_secret=settings.slack_signing_secret
)

api = FastAPI(title="Slack Analytics Bot")
handler = SlackRequestHandler(slack_app)

user_sessions = {}

class SessionManager:
    @staticmethod
    def get_session(user_id: str) -> Dict[str, Any]:
        if user_id not in user_sessions:
            user_sessions[user_id] = {
                "last_query": None,
                "last_sql": None,
                "last_results": None,
                "query_history": []
            }
        return user_sessions[user_id]
    
    @staticmethod
    def update_session(user_id: str, query: str, sql: str, results: list):
        session = SessionManager.get_session(user_id)
        session["last_query"] = query
        session["last_sql"] = sql
        session["last_results"] = results
        session["query_history"].append({
            "query": query,
            "sql": sql,
            "timestamp": datetime.now().isoformat()
        })
        session["query_history"] = session["query_history"][-10:]

def format_table_for_slack(data: list, max_rows: int = 10) -> str:
    if not data:
        return "No data to display."
    
    display_data = data[:max_rows]
    
    df = pd.DataFrame(display_data)
    
    table_str = "```\n"
    table_str += df.to_string(index=False, max_cols=10)
    if len(data) > max_rows:
        table_str += f"\n... and {len(data) - max_rows} more rows"
    table_str += "\n```"
    
    return table_str

def upload_csv_to_slack(client, channel: str, data: list, filename: str, user_query: str) -> bool:
    try:
        if not data:
            return False
        
        df = pd.DataFrame(data)
        csv_buffer = io.StringIO()
        df.to_csv(csv_buffer, index=False)
        csv_content = csv_buffer.getvalue()
        csv_buffer.close()
        
        csv_bytes = csv_content.encode('utf-8')
        
        response = client.files_upload_v2(
            channel=channel,
            file=io.BytesIO(csv_bytes),
            filename=filename,
            title="📊 App Analytics Export",
            initial_comment=f"📄 **{filename}**\n📈 Contains {len(data):,} records\n💬 Query: _{user_query}_\n⏰ Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        
        return response["ok"]
        
    except Exception as e:
        print(f"Error uploading CSV to Slack: {str(e)}")
        return False

@slack_app.event("app_mention")
def handle_app_mention(event, say, client):
    """Handle @Analytics Bot mentions in channels"""
    import re
    
    text = event["text"]
    clean_text = re.sub(r'<@[A-Z0-9]+>\s*', '', text).strip()
    
    if not clean_text:
        say("Hi! Ask me questions about our app portfolio analytics!")
        return
    
    fake_message = {
        "user": event["user"],
        "channel": event["channel"], 
        "text": clean_text
    }
    
    handle_message(fake_message, say, client)

@slack_app.message("")
def handle_message(message, say, client):
    user_id = message["user"]
    channel = message["channel"]
    user_input = message["text"].strip()
    
    if message.get("bot_id") or not user_input:
        return
    
    try:
        response = llm_service.process_question(user_input, session_id=user_id)
        
        if response.get('type') == 'greeting':
            say(f"Hello <@{user_id}>! I'm your app portfolio analytics assistant. Ask me questions about our mobile apps, their performance, revenue, or user metrics!")
            return
        
        elif response.get('type') == 'help':
            help_text = """
*App Portfolio Analytics Bot*

I can help you analyze our mobile app portfolio data. Here's what you can ask:

*Simple Questions:*
• "How many apps do we have?"
• "What's the total revenue for TikTok?"
• "Which platform performs better?"

*Complex Analysis:*
• "Which country generates the most revenue?"
• "List all iOS apps sorted by popularity"
• "Show apps with biggest UA spend change"

*Export & SQL:*
• "export this as csv" - Export last results as CSV file
• "show me the sql" - See the SQL query used
• "download the data" - Get CSV file
• "how did you calculate this?" - See underlying query

*Example Questions:*
• "Which apps had the highest installs last month?"
• "Compare iOS vs Android revenue"
• "Show top 5 countries by ad revenue"
• "What's the average UA cost per install?"

Just ask naturally - I'll understand! 🚀
            """
            say(help_text)
            return
        
        elif response.get('type') == 'rejection':
            say(response['message'])
            return
        
        elif response.get('type') == 'error':
            say(f"❌ {response['message']}")
            return
        
        elif response.get('type') == 'sql_statement':
            say(response['message'])
            if response.get('sql_query'):
                say(f"```sql\n{response['sql_query']}\n```")
            return
        
        elif response.get('type') == 'csv_export':
            handle_csv_export_from_response(user_id, channel, client, say, response)
            return
        
        results = response.get('data', [])
        
        SessionManager.update_session(
            user_id, 
            user_input, 
            response.get('sql_query', ''), 
            results
        )
        
        say(response['message'])
        
        if results and response.get('type') == 'table':
            table_text = format_table_for_slack(results)
            say(table_text)
        
        if results:
            record_count = len(results)
            hints = f"\n📊 *{record_count} record(s) found*"
            hints += "\n💡 *Tip:* Type 'export to csv' to download this data or 'show me the sql' to see the query used."
            say(hints)
    
    except Exception as e:
        error_msg = f"Sorry, I encountered an error: {str(e)}\n\nPlease try rephrasing your question or ask for help."
        say(error_msg)

def handle_csv_export_from_response(user_id: str, channel: str, client, say, response: dict):
    """Handle CSV export when LLM service detects export intent"""
    try:
        if response.get('success') and response.get('csv_data'):
            csv_data = response.get('csv_data')
            filename = response.get('filename', 'app_analytics.csv')
            record_count = response.get('record_count', 0)
            
            success = upload_csv_to_slack(
                client=client,
                channel=channel,
                data=None,
                filename=filename,
                user_query="Data export request",
                csv_data=csv_data
            )
            
            if success:
                say(f"✅ Successfully exported {record_count:,} records to CSV!")
            else:
                say("❌ Failed to export CSV file. Please try again.")
        else:
            say(response.get('message', '❌ No data available to export. Please run a data query first.'))
    
    except Exception as e:
        say(f"❌ Export failed: {str(e)}")

def upload_csv_to_slack(client, channel: str, data: list = None, filename: str = "", 
                       user_query: str = "", csv_data: str = None) -> bool:
    try:
        if csv_data:
            csv_content = csv_data
        elif data:
            df = pd.DataFrame(data)
            csv_buffer = io.StringIO()
            df.to_csv(csv_buffer, index=False)
            csv_content = csv_buffer.getvalue()
            csv_buffer.close()
        else:
            return False
        
        csv_bytes = csv_content.encode('utf-8')
        
        response = client.files_upload_v2(
            channel=channel,
            file=io.BytesIO(csv_bytes),
            filename=filename,
            title="App Analytics Export",
            initial_comment=f"📄 **{filename}**\n💬 Query: _{user_query}_\n⏰ Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        
        return response["ok"]
        
    except Exception as e:
        print(f"Error uploading CSV to Slack: {str(e)}")
        return False

def handle_csv_export(user_id: str, channel: str, client, say):
    session = SessionManager.get_session(user_id)
    
    if not session["last_results"]:
        say("❌ No recent query results to export. Please run a data query first.")
        return
    
    try:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f"app_analytics_{timestamp}.csv"
        
        success = upload_csv_to_slack(
            client=client,
            channel=channel,
            data=session["last_results"],
            filename=filename,
            user_query=session["last_query"]
        )
        
        if success:
            say(f"✅ Successfully exported {len(session['last_results']):,} records to CSV!")
        else:
            say("❌ Failed to export CSV file. Please try again.")
    
    except Exception as e:
        say(f"❌ Export failed: {str(e)}")

def handle_sql_request(user_id: str, user_input: str, say):
    """Handle SQL query requests"""
    session = SessionManager.get_session(user_id)
    
    if not session["last_sql"]:
        say("❌ No recent SQL query available. Please run a data query first.")
        return
    
    sql_text = f"```sql\n{session['last_sql']}\n```"
    say(f"Here's the SQL query I used for: _{session['last_query']}_\n\n{sql_text}")

@api.post("/slack/events")
async def endpoint(req: Request):
    print("Incoming Slack request")
    body = await req.json()
    if body.get("type") == "url_verification":
        return body["challenge"]
    return await handler.handle(req)

@api.get("/")
async def root():
    return {"message": "Slack Analytics Bot is running!"}

@api.get("/health")
async def health():
    try:
        health_check = llm_service.health_check()
        return {
            "status": "healthy", 
            "timestamp": datetime.now().isoformat(),
            "llm_service": health_check
        }
    except Exception as e:
        return {
            "status": "unhealthy",
            "error": str(e),
            "timestamp": datetime.now().isoformat()
        }

@api.get("/download/{file_id}")
async def download_csv(file_id: str):
    """Download CSV file endpoint (backup method)"""
    filepath = f"/tmp/app_analytics_{file_id}.csv"
    if os.path.exists(filepath):
        return FileResponse(
            filepath,
            media_type="text/csv",
            filename=f"app_analytics_{file_id}.csv"
        )
    return {"error": "File not found"}

if __name__ == "__main__":
    port = int(os.getenv("APP_PORT", 12000))
    uvicorn.run(
        "slack_bot:api",
        host="0.0.0.0",
        port=port,
        reload=True
    )
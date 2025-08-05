
from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate
from langchain.schema import HumanMessage, SystemMessage
from langchain_community.utilities import SQLDatabase
from langchain.chains import create_sql_query_chain
from langchain_community.tools.sql_database.tool import QuerySQLDataBaseTool
import os
import re
import logging
import csv
import io
from typing import Dict, Any, List, Tuple, Optional
import json
from datetime import datetime, timedelta
from functools import lru_cache
import hashlib
from app.models.database import db_manager
from app.core.config import settings

logger = logging.getLogger(__name__)

class LLMServiceError(Exception):
    """Custom exception for LLM service errors"""
    pass

class ConversationContext:
    def __init__(self):
        self.query_history = []
        self.sql_history = []
        self.last_results = None
        self.last_sql = None
        self.conversation_id = None
    
    def add_query(self, user_input: str, sql_query: str, results: List[Dict]):
        self.query_history.append({
            'timestamp': datetime.now(),
            'user_input': user_input,
            'sql_query': sql_query,
            'results': results,
            'result_count': len(results) if results else 0
        })
        self.sql_history.append(sql_query)
        self.last_results = results
        self.last_sql = sql_query
        
        if len(self.query_history) > 10:
            self.query_history = self.query_history[-10:]
            self.sql_history = self.sql_history[-10:]
    
    def get_last_query_context(self) -> Optional[Dict]:
        return self.query_history[-1] if self.query_history else None
    
    def find_relevant_sql(self, user_input: str) -> Optional[str]:
        user_lower = user_input.lower()
        
        if 'first' in user_lower or 'initial' in user_lower:
            return self.sql_history[0] if self.sql_history else None
        elif 'last' in user_lower or 'previous' in user_lower:
            return self.sql_history[-1] if self.sql_history else None
        elif 'all the apps' in user_lower:
            for i in reversed(range(len(self.query_history))):
                if 'app' in self.query_history[i]['user_input'].lower():
                    return self.query_history[i]['sql_query']
        
        return self.last_sql

class LLMService:
    def __init__(self):
        try:
            self.llm = ChatOpenAI(
                model=settings.openai_model or "gpt-4o",
                temperature=0.1,
                api_key=settings.openai_api_key,
                base_url=settings.openai_proxy_url,
                max_retries=3,
                request_timeout=30,
            )
            
            self.db = SQLDatabase.from_uri(settings.database_url)
            
            self.sql_chain = self._create_enhanced_sql_chain()
            
            self.conversation_memory = {}
            
            self._query_cache = {}
            self._cache_timestamps = {}
            self._cache_ttl = timedelta(minutes=30)
            
            self._intent_cache = {}
            self._intent_cache_timestamps = {}
            self._intent_cache_ttl = timedelta(hours=24)
            
            self._conversations = {}
            
            logger.info("LLM Service initialized successfully")
            
        except Exception as e:
            logger.error(f"Failed to initialize LLM service: {str(e)}")
            raise LLMServiceError(f"Initialization failed: {str(e)}")
    
    def _get_conversation(self, session_id: str = "default") -> ConversationContext:
        if session_id not in self._conversations:
            self._conversations[session_id] = ConversationContext()
            self._conversations[session_id].conversation_id = session_id
        return self._conversations[session_id]
    
    def _create_enhanced_sql_chain(self):
        sql_prompt = ChatPromptTemplate.from_messages([
            ("system", """You are an expert SQL analyst for a mobile app portfolio analytics system.
            
            CRITICAL RULES:
            1. ONLY use columns that exist in the provided schema
            2. Do NOT use date functions like MONTH(), YEAR(), DATE() unless you see date columns in schema
            3. Use simple SQL syntax - avoid complex functions that may not be supported
            4. Always use standard SQL that works across different databases
            5. Use meaningful column aliases for better readability
            6. Use GROUP BY for aggregations and ORDER BY for sorting
            7. Limit results to reasonable numbers (LIMIT 10-20) unless specifically requested
            8. For revenue calculations, sum both in_app_revenue and ads_revenue if they exist
            9. For popularity metrics, use install counts if available
            10. For time comparisons, only use date columns if they exist in the schema
            11. When comparing time periods, ensure date columns are properly formatted
            
            Available Schema:
            {schema}
            
            Return ONLY the SQL query without any explanations or markdown formatting.
            DO NOT use functions or columns not shown in the schema above.
            """),
            ("human", "{question}")
        ])
        
        return sql_prompt | self.llm
    
    @lru_cache(maxsize=1)
    def _get_schema_info(self) -> str:
        try:
            return db_manager.get_schema_info()
        except Exception as e:
            logger.error(f"Failed to get schema info: {str(e)}")
            return "Schema information unavailable"
    
    def _get_cache_key(self, user_input: str) -> str:
        normalized_input = re.sub(r'\s+', ' ', user_input.lower().strip())
        return hashlib.md5(normalized_input.encode()).hexdigest()
    
    def _is_cache_valid(self, cache_key: str) -> bool:
        if cache_key not in self._cache_timestamps:
            return False
        
        timestamp = self._cache_timestamps[cache_key]
        return datetime.now() - timestamp < self._cache_ttl
    
    def _cache_query(self, cache_key: str, query: str):
        self._query_cache[cache_key] = query
        self._cache_timestamps[cache_key] = datetime.now()
        
        if len(self._query_cache) > 1000:
            self._cleanup_cache()
    
    def _cleanup_cache(self):
        current_time = datetime.now()
        expired_keys = [
            key for key, timestamp in self._cache_timestamps.items()
            if current_time - timestamp > self._cache_ttl
        ]
        
        for key in expired_keys:
            self._query_cache.pop(key, None)
            self._cache_timestamps.pop(key, None)
        
        logger.info(f"Cleaned up {len(expired_keys)} expired cache entries")
    
    def is_relevant_query(self, user_input: str) -> bool:
        user_lower = user_input.lower()
        
        meta_patterns = [
            'export', 'csv', 'download', 'show.*sql', 'sql.*statement', 
            'query.*used', 'underlying.*sql', 'how.*did.*you'
        ]
        
        for pattern in meta_patterns:
            if re.search(pattern, user_lower):
                return True
        
        relevance_prompt = ChatPromptTemplate.from_messages([
            ("system", """You are a query classifier for a mobile app portfolio analytics system.
            
            The system handles queries about:
            - Mobile app performance metrics (installs, revenue, user acquisition)
            - Platform comparisons (iOS vs Android)
            - Geographic performance analysis
            - Time-based analytics and trends
            - App portfolio management
            - Business intelligence for mobile apps
            - Data export requests (CSV, SQL statements)
            
            Respond with ONLY 'YES' if the query is related to mobile app analytics,
            or 'NO' if it's completely off-topic.
            
            Examples:
            ✓ "Show me top performing apps" -> YES
            ✓ "Export this as CSV" -> YES
            ✓ "Show me the SQL you used" -> YES
            ✓ "Which country has highest revenue?" -> YES
            ✗ "What's the weather today?" -> NO
            ✗ "How do I cook pasta?" -> NO
            """),
            ("human", "Query: {input}")
        ])
        
        try:
            chain = relevance_prompt | self.llm
            response = chain.invoke({"input": user_input})
            is_relevant = response.content.strip().upper() == "YES"
            
            logger.info(f"Query relevance check: '{user_input[:50]}...' -> {is_relevant}")
            return is_relevant
            
        except Exception as e:
            logger.error(f"Error in relevance detection: {str(e)}")
            return self._fallback_relevance_check(user_input)
    
    def _fallback_relevance_check(self, user_input: str) -> bool:
        app_keywords = [
            'app', 'apps', 'install', 'revenue', 'platform', 'country',
            'ios', 'android', 'download', 'user', 'acquisition', 'cost',
            'performance', 'analytics', 'metrics', 'portfolio', 'export',
            'csv', 'sql', 'query', 'popularity', 'ua spend'
        ]
        
        user_lower = user_input.lower()
        return any(keyword in user_lower for keyword in app_keywords)
    
    def _detect_query_type(self, user_input: str, context: ConversationContext) -> str:
        
        cache_key = f"intent_{hashlib.md5(user_input.lower().strip().encode()).hexdigest()}"
        
        if (cache_key in self._intent_cache and 
            cache_key in self._intent_cache_timestamps and
            datetime.now() - self._intent_cache_timestamps[cache_key] < self._intent_cache_ttl):
            return self._intent_cache[cache_key]
        
        intent_prompt = ChatPromptTemplate.from_messages([
            ("system", """You are an intent classifier for a mobile app analytics chatbot.

    Classify the user's input into ONE of these categories:

    1. **greeting** - User is saying hello, hi, good morning, etc.
    2. **help** - User wants to know what the bot can do, asking for help, commands, capabilities  
    3. **csv_export** - User wants to export/download/save data as CSV, spreadsheet, or file
    4. **sql_request** - User wants to see the SQL query, understand how data was calculated
    5. **data_query** - User wants to analyze app data, get metrics, ask about performance

    Key Rules:
    - "Show me X" = data_query (want to see data)
    - "Export X" = csv_export (want to download data) 
    - "How did you X" = sql_request (want to understand process)
    - Focus on PRIMARY intent

    Examples:
    "Hello there!" → greeting
    "What can you help me with?" → help
    "Export this to Excel" → csv_export  
    "How did you calculate this?" → sql_request
    "Show me revenue by country" → data_query
    "I need this data in a file" → csv_export
    "Can I see the underlying query?" → sql_request
    "Download the results" → csv_export
    "Good morning bot" → greeting

    Respond with ONLY: greeting, help, csv_export, sql_request, or data_query"""),
            ("human", "Classify: {input}")
        ])
        
        try:
            chain = intent_prompt | self.llm
            response = chain.invoke({"input": user_input})
            intent = response.content.strip().lower()
            
            valid_intents = ['greeting', 'help', 'csv_export', 'sql_request', 'data_query']
            if intent not in valid_intents:
                logger.warning(f"Invalid intent '{intent}' for input '{user_input[:50]}...', using fallback")
                intent = self._fallback_intent_detection(user_input)
            
            self._intent_cache[cache_key] = intent
            self._intent_cache_timestamps[cache_key] = datetime.now()
            
            if len(self._intent_cache) > 1000:
                self._cleanup_intent_cache()
            
            logger.info(f"Intent classified: '{user_input[:50]}...' → {intent}")
            return intent
            
        except Exception as e:
            logger.error(f"LLM intent classification failed: {str(e)}")
            return self._fallback_intent_detection(user_input)

    def _fallback_intent_detection(self, user_input: str) -> str:
        user_lower = user_input.lower().strip()
        
        if any(word in user_lower for word in ['hello', 'hi', 'hey', 'morning', 'afternoon', 'evening']):
            return "greeting"
        elif any(phrase in user_lower for phrase in ['help', 'what can you', 'capabilities', 'what do you', 'how do i']):
            return "help"  
        elif any(word in user_lower for word in ['export', 'download', 'csv', 'file', 'save', 'excel', 'spreadsheet']):
            return "csv_export"
        elif any(phrase in user_lower for phrase in ['sql', 'query', 'calculate', 'how did you', 'methodology', 'computed']):
            return "sql_request"
        else:
            return "data_query"

    def _cleanup_intent_cache(self):
        current_time = datetime.now()
        expired_keys = [
            key for key, timestamp in self._intent_cache_timestamps.items()
            if current_time - timestamp > self._intent_cache_ttl
        ]
        
        for key in expired_keys:
            self._intent_cache.pop(key, None)
            self._intent_cache_timestamps.pop(key, None)
        
        logger.info(f"Cleaned up {len(expired_keys)} expired intent cache entries")
    
    def generate_sql_query(self, user_input: str) -> str:
        cache_key = self._get_cache_key(user_input)
        
        if self._is_cache_valid(cache_key):
            logger.info(f"Using cached query for: {user_input[:50]}...")
            return self._query_cache[cache_key]
        
        try:
            schema_info = self._get_schema_info()
            
            if not schema_info or schema_info == "Schema information unavailable":
                return self._generate_fallback_query(user_input)
            
            response = self.sql_chain.invoke({
                "question": user_input,
                "schema": schema_info
            })
            
            sql_query = self._clean_and_validate_sql(response.content)
            
            self._cache_query(cache_key, sql_query)
            
            logger.info(f"Generated SQL query for: {user_input[:50]}...")
            return sql_query
            
        except Exception as e:
            logger.error(f"Error generating SQL query: {str(e)}")
            try:
                fallback_query = self._generate_fallback_query(user_input)
                logger.info("Using fallback query generation")
                return fallback_query
            except:
                raise LLMServiceError(f"Failed to generate SQL query: {str(e)}")
    
    def _generate_fallback_query(self, user_input: str) -> str:
        user_lower = user_input.lower()
        
        if "how many apps" in user_lower or "total apps" in user_lower or "count.*apps" in user_lower:
            return "SELECT COUNT(DISTINCT app_name) as total_apps FROM app_metrics"
        
        elif "how many ios apps" in user_lower:
            return "SELECT COUNT(DISTINCT app_name) as ios_apps FROM app_metrics WHERE platform = 'iOS'"
        
        elif "performance" in user_lower and "app" in user_lower:
            return """
                SELECT app_name, platform,
                       SUM(installs) as total_installs,
                       SUM(in_app_revenue + ads_revenue) as total_revenue
                FROM app_metrics 
                GROUP BY app_name, platform 
                ORDER BY total_revenue DESC 
                LIMIT 10
            """
        
        elif "country" in user_lower and "revenue" in user_lower:
            return """
                SELECT country, 
                       SUM(in_app_revenue + ads_revenue) as total_revenue,
                       SUM(installs) as total_installs
                FROM app_metrics 
                GROUP BY country 
                ORDER BY total_revenue DESC 
                LIMIT 10
            """
        
        elif "ios" in user_lower and "popularity" in user_lower:
            return """
                SELECT app_name, 
                       SUM(installs) as total_installs
                FROM app_metrics 
                WHERE platform = 'iOS'
                GROUP BY app_name 
                ORDER BY total_installs DESC
                LIMIT 20
            """
        
        elif "ua spend" in user_lower or "acquisition cost" in user_lower:
            return """
                SELECT app_name,
                       AVG(ua_cost) as avg_ua_cost,
                       SUM(installs) as total_installs
                FROM app_metrics 
                GROUP BY app_name 
                ORDER BY avg_ua_cost DESC
                LIMIT 10
            """
        
        else:
            return """
                SELECT app_name, platform, 
                       SUM(installs) as total_installs,
                       SUM(in_app_revenue + ads_revenue) as total_revenue
                FROM app_metrics 
                GROUP BY app_name, platform 
                ORDER BY total_revenue DESC 
                LIMIT 10
            """
    
    def _clean_and_validate_sql(self, sql_query: str) -> str:
        sql_query = re.sub(r'```sql\n?', '', sql_query)
        sql_query = re.sub(r'```\n?', '', sql_query)
        sql_query = sql_query.strip()
        
        lines = sql_query.split('\n')
        sql_lines = []
        in_query = False
        
        for line in lines:
            line = line.strip()
            if line.upper().startswith(('SELECT', 'WITH')):
                in_query = True
            if in_query:
                sql_lines.append(line)
            if line.endswith(';'):
                break
        
        sql_query = '\n'.join(sql_lines)
        
        dangerous_patterns = [
            r'\bDROP\b', r'\bDELETE\b', r'\bUPDATE\b', r'\bINSERT\b',
            r'\bALTER\b', r'\bCREATE\b', r'\bTRUNCATE\b', r'\bEXEC\b',
            r'--', r'/\*', r'\*/', r';.*SELECT', r'UNION.*SELECT'
        ]
        
        for pattern in dangerous_patterns:
            if re.search(pattern, sql_query, re.IGNORECASE):
                raise LLMServiceError(f"Potentially dangerous SQL pattern detected: {pattern}")
        
        if not re.search(r'\bSELECT\b', sql_query, re.IGNORECASE):
            raise LLMServiceError("Generated query must be a SELECT statement")
        
        return sql_query
    
    def determine_response_type(self, user_input: str, results: List[Dict]) -> str:
        if not results:
            return "simple"
        
        simple_patterns = [
            r'how many.*apps?',
            r'total.*apps?',
            r'count.*apps?',
            r'number.*apps?',
            r'what.*total'
        ]
        
        for pattern in simple_patterns:
            if re.search(pattern, user_input.lower()):
                return "simple"
        
        if len(results) == 1 and len(results[0]) <= 2:
            return "simple"
        
        return "table"
    
    def format_response(self, user_input: str, results: List[Dict], sql_query: str) -> Dict[str, Any]:
        if not results:
            return {
                "type": "simple",
                "message": "No data found matching your criteria. Try adjusting your query or check if the data exists.",
                "sql_query": sql_query,
                "data": [],
                "can_export": False
            }
        
        response_type = self.determine_response_type(user_input, results)
        
        try:
            if response_type == "simple":
                message = self._generate_simple_response(user_input, results)
            else:
                message = self._generate_table_response(user_input, results)
            
            return {
                "type": response_type,
                "message": message,
                "sql_query": sql_query,
                "data": results,
                "can_export": len(results) > 0,
                "result_count": len(results)
            }
            
        except Exception as e:
            logger.error(f"Error formatting response: {str(e)}")
            return {
                "type": "simple",
                "message": f"Found {len(results)} result(s) for your query.",
                "sql_query": sql_query,
                "data": results,
                "can_export": len(results) > 0,
                "result_count": len(results)
            }
    
    def _generate_simple_response(self, user_input: str, results: List[Dict]) -> str:
        if len(results) == 1 and len(results[0]) == 1:
            value = list(results[0].values())[0]
            
            if isinstance(value, (int, float)):
                if value >= 1000000:
                    formatted_value = f"{value/1000000:.1f}M"
                elif value >= 1000:
                    formatted_value = f"{value/1000:.1f}K"
                else:
                    formatted_value = f"{value:,}"
            else:
                formatted_value = str(value)
            
            if "how many" in user_input.lower() and "apps" in user_input.lower():
                return f"We have **{formatted_value}** apps in our portfolio."
            elif "revenue" in user_input.lower():
                return f"The total revenue is **${formatted_value}**."
            elif "installs" in user_input.lower():
                return f"Total installs: **{formatted_value}**"
            else:
                return f"The result is: **{formatted_value}**"
        
        return self._generate_llm_response(user_input, results, simple=True)
    
    def _generate_table_response(self, user_input: str, results: List[Dict]) -> str:
        return self._generate_llm_response(user_input, results, simple=False)
    
    def _generate_llm_response(self, user_input: str, results: List[Dict], simple: bool = False) -> str:
        try:
            response_prompt = ChatPromptTemplate.from_messages([
                ("system", f"""You are a data analyst assistant for mobile app portfolio analytics.
                
                {'Generate a brief, conversational response highlighting the key finding.' if simple else '''
                Provide a comprehensive analysis including:
                1. Brief summary of what the data shows
                2. Key insights and patterns
                3. Any assumptions made (time period, metrics used)
                4. Business implications if relevant
                
                For "popularity" queries, explain that popularity is measured by install count.
                For revenue queries, note that this includes both in-app purchases and advertising revenue.
                For time-based queries, mention the time period assumptions.
                
                Keep it professional but conversational. The data table will be shown separately.'''}
                
                Format numbers clearly (use K for thousands, M for millions).
                Use markdown formatting for emphasis (**bold** for key numbers).
                """),
                ("human", "User asked: {question}\n\nQuery results: {results}\n\nProvide your analysis:")
            ])
            
            chain = response_prompt | self.llm
            response = chain.invoke({
                "question": user_input,
                "results": json.dumps(results[:10], indent=2)  # Limit for token efficiency
            })
            
            return response.content
            
        except Exception as e:
            logger.error(f"Error generating LLM response: {str(e)}")
            if simple:
                return f"Found {len(results)} result(s) for your query."
            else:
                return f"Analysis complete. Found {len(results)} records. The data shows results for your query about our app portfolio."
    
    def export_to_csv(self, results: List[Dict], session_id: str = "default") -> Dict[str, Any]:
        try:
            if not results:
                return {
                    "success": False,
                    "message": "No data to export. Please run a query first.",
                    "csv_data": None
                }
            
            output = io.StringIO()
            if results:
                fieldnames = results[0].keys()
                writer = csv.DictWriter(output, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(results)
            
            csv_content = output.getvalue()
            output.close()
            
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"app_analytics_{timestamp}.csv"
            
            return {
                "success": True,
                "message": f"Successfully exported {len(results)} records to CSV.",
                "csv_data": csv_content,
                "filename": filename,
                "record_count": len(results)
            }
            
        except Exception as e:
            logger.error(f"Error exporting to CSV: {str(e)}")
            return {
                "success": False,
                "message": f"Failed to export data: {str(e)}",
                "csv_data": None
            }
    
    def get_sql_statement(self, user_input: str, context: ConversationContext) -> Dict[str, Any]:
        try:
            sql_query = context.find_relevant_sql(user_input)
            
            if not sql_query:
                return {
                    "success": False,
                    "message": "I don't have any previous queries to show. Please ask a data question first.",
                    "sql_query": None
                }
            
            formatted_sql = self._format_sql_for_display(sql_query)
            
            return {
                "success": True,
                "message": "Here's the SQL statement I used:",
                "sql_query": formatted_sql,
                "raw_sql": sql_query
            }
            
        except Exception as e:
            logger.error(f"Error retrieving SQL statement: {str(e)}")
            return {
                "success": False,
                "message": "Sorry, I couldn't retrieve the SQL statement.",
                "sql_query": None
            }
    
    def _format_sql_for_display(self, sql_query: str) -> str:
        sql_query = re.sub(r'\s+', ' ', sql_query.strip())
        sql_query = sql_query.replace('SELECT', '\nSELECT')
        sql_query = sql_query.replace('FROM', '\nFROM')
        sql_query = sql_query.replace('WHERE', '\nWHERE')
        sql_query = sql_query.replace('GROUP BY', '\nGROUP BY')
        sql_query = sql_query.replace('ORDER BY', '\nORDER BY')
        sql_query = sql_query.replace('LIMIT', '\nLIMIT')
        
        return sql_query.strip()
    
    def get_rejection_message(self) -> str:
        messages = [
            "I specialize in mobile app portfolio analytics. Please ask about app performance, revenue, installs, or user metrics.",
            "I can help with questions about our app portfolio - try asking about app revenue, install counts, or platform performance.",
            "My expertise is in app analytics and business intelligence. Ask me about our mobile apps' performance data!",
        ]
        import random
        return random.choice(messages)
    
    def process_question(self, user_input: str, session_id: str = "default") -> Dict[str, Any]:
        start_time = datetime.now()
        context = self._get_conversation(session_id)
        
        try:
            if not user_input or not user_input.strip():
                return {
                    "type": "error",
                    "message": "Please provide a valid question about your app portfolio.",
                    "data": []
                }
            
            user_input = user_input.strip()
            logger.info(f"Processing question: {user_input[:100]}...")
            
            query_type = self._detect_query_type(user_input, context)
            
            if query_type == "greeting":
                return {
                    "type": "greeting",
                    "message": "Hello! I'm your app portfolio analytics assistant.",
                    "data": []
                }
            
            if query_type == "help":
                return {
                    "type": "help", 
                    "message": "Here's what I can help you with:",
                    "data": []
                }
            
            if not self.is_relevant_query(user_input):
                return {
                    "type": "rejection",
                    "message": self.get_rejection_message(),
                    "data": []
                }
            
            if query_type == "csv_export":
                if not context.last_results:
                    return {
                        "type": "simple",
                        "message": "No data to export. Please run a data query first, then request the export.",
                        "data": []
                    }
                
                export_result = self.export_to_csv(context.last_results, session_id)
                return {
                    "type": "csv_export",
                    "message": export_result["message"],
                    "data": context.last_results,
                    "csv_data": export_result.get("csv_data"),
                    "filename": export_result.get("filename"),
                    "success": export_result["success"],
                    "record_count": export_result.get("record_count", 0)
                }
            
            if query_type == "sql_request":
                sql_result = self.get_sql_statement(user_input, context)
                return {
                    "type": "sql_statement",
                    "message": sql_result["message"],
                    "sql_query": sql_result.get("sql_query"),
                    "raw_sql": sql_result.get("raw_sql"),
                    "success": sql_result["success"],
                    "data": []
                }
            
            sql_query = self.generate_sql_query(user_input)
            
            try:
                results = db_manager.execute_query(sql_query)
            except Exception as db_error:
                logger.error(f"Database query failed: {str(db_error)}")
                try:
                    fallback_query = self._generate_fallback_query(user_input)
                    results = db_manager.execute_query(fallback_query)
                    sql_query = fallback_query
                    logger.info("Used fallback query after database error")
                except Exception as fallback_error:
                    return {
                        "type": "error",
                        "message": f"Sorry, I encountered an error: {str(db_error)}. Please try rephrasing your question or ask for help.",
                        "data": []
                    }
            
            context.add_query(user_input, sql_query, results)
            
            response = self.format_response(user_input, results, sql_query)
            
            processing_time = (datetime.now() - start_time).total_seconds()
            logger.info(f"Question processed successfully in {processing_time:.2f}s")
            
            return response
            
        except LLMServiceError as e:
            logger.error(f"LLM service error: {str(e)}")
            return {
                "type": "error",
                "message": f"I encountered an issue processing your question: {str(e)}",
                "data": []
            }
        except Exception as e:
            logger.error(f"Unexpected error processing question: {str(e)}")
            return {
                "type": "error",
                "message": "I'm experiencing technical difficulties. Please try again or rephrase your question.",
                "data": []
            }

    def health_check(self) -> Dict[str, Any]:
        try:
            test_response = self.llm.invoke([HumanMessage(content="Hello")])
            
            test_query = "SELECT 1 as test"
            db_manager.execute_query(test_query)
            
            return {
                "status": "healthy",
                "llm_connection": "ok",
                "database_connection": "ok",
                "cache_size": len(self._query_cache),
                "active_conversations": len(self._conversations),
                "timestamp": datetime.now().isoformat()
            }
        except Exception as e:
            return {
                "status": "unhealthy",
                "error": str(e),
                "timestamp": datetime.now().isoformat()
            }

try:
    llm_service = LLMService()
    logger.info("Production LLM service initialized successfully")
except Exception as e:
    logger.error(f"Failed to initialize LLM service: {str(e)}")
    raise
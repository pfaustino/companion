import sqlite3
import os
import uuid
from datetime import datetime

class Database:
    def __init__(self, db_path=None):
        if db_path is None:
            db_path = os.environ.get("DB_PATH") or "dev.db"
        
        # Ensure parent directory exists if a path is specified
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            try:
                os.makedirs(db_dir, exist_ok=True)
            except Exception as e:
                print(f"[Database] Warning: Failed to create database directory {db_dir}: {e}")

        self.db_path = db_path
        self.init_db()

    def get_connection(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        with self.get_connection() as conn:
            # Create settings table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            
            # Create agents table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    systemPrompt TEXT,
                    discordToken TEXT,
                    llmProvider TEXT NOT NULL DEFAULT 'openrouter',
                    llmModel TEXT NOT NULL DEFAULT 'google/gemini-flash-1.5',
                    voiceProvider TEXT NOT NULL DEFAULT 'none',
                    voiceId TEXT
                )
            """)

            # Create memories table (Short-Term Memory)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agentId TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    createdAt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (agentId) REFERENCES agents (id) ON DELETE CASCADE
                )
            """)

            # Create long_term_memories table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS long_term_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agentId TEXT NOT NULL,
                    content TEXT NOT NULL,
                    createdAt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (agentId) REFERENCES agents (id) ON DELETE CASCADE
                )
            """)

            # Create episodic_memories table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS episodic_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agentId TEXT NOT NULL,
                    content TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    createdAt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (agentId) REFERENCES agents (id) ON DELETE CASCADE
                )
            """)

            # Create tasks table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agentId TEXT NOT NULL,
                    parentId INTEGER,
                    title TEXT NOT NULL,
                    description TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    createdAt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updatedAt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (agentId) REFERENCES agents (id) ON DELETE CASCADE,
                    FOREIGN KEY (parentId) REFERENCES tasks (id) ON DELETE CASCADE
                )
            """)

            # Create task_dependencies table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS task_dependencies (
                    taskId INTEGER NOT NULL,
                    dependsOnTaskId INTEGER NOT NULL,
                    PRIMARY KEY (taskId, dependsOnTaskId),
                    FOREIGN KEY (taskId) REFERENCES tasks (id) ON DELETE CASCADE,
                    FOREIGN KEY (dependsOnTaskId) REFERENCES tasks (id) ON DELETE CASCADE
                )
            """)

            # Create task_logs table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS task_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    taskId INTEGER NOT NULL,
                    logType TEXT NOT NULL,
                    message TEXT NOT NULL,
                    createdAt TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (taskId) REFERENCES tasks (id) ON DELETE CASCADE
                )
            """)

            conn.commit()

            # Insert default settings if they don't exist
            defaults = [
                ("OPENROUTER_API_KEY", ""),
                ("FISHAUDIO_API_KEY", ""),
                ("OLLAMA_URL", "http://localhost:11434"),
                ("XTTS_URL", "http://localhost:5021"),
                ("AUTONOMOUS_DIALOGUE", "false")
            ]
            for key, val in defaults:
                conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, val))
            conn.commit()

    # --- Settings Helpers ---
    def get_settings(self):
        with self.get_connection() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            settings_dict = {row["key"]: row["value"] for row in rows}
            
            # Allow environment variables to override or act as defaults
            for key in ["OPENROUTER_API_KEY", "FISHAUDIO_API_KEY", "OLLAMA_URL", "XTTS_URL", "AUTONOMOUS_DIALOGUE"]:
                env_val = os.environ.get(key)
                if env_val is not None:
                    settings_dict[key] = env_val
            return settings_dict

    def set_setting(self, key, value):
        with self.get_connection() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
            conn.commit()

    # --- Agents Helpers ---
    def get_agents(self):
        with self.get_connection() as conn:
            rows = conn.execute("SELECT * FROM agents").fetchall()
            return [dict(row) for row in rows]

    def get_agent(self, agent_id):
        with self.get_connection() as conn:
            row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
            return dict(row) if row else None

    def create_agent(self, name, systemPrompt=None, discordToken=None, 
                     llmProvider='openrouter', llmModel='google/gemini-flash-1.5', 
                     voiceProvider='none', voiceId=None):
        agent_id = str(uuid.uuid4())
        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO agents (id, name, systemPrompt, discordToken, llmProvider, llmModel, voiceProvider, voiceId)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (agent_id, name, systemPrompt, discordToken, llmProvider, llmModel, voiceProvider, voiceId))
            conn.commit()
        return self.get_agent(agent_id)

    def update_agent(self, agent_id, data):
        fields = []
        values = []
        for k, v in data.items():
            fields.append(f"{k} = ?")
            values.append(v)
        values.append(agent_id)
        
        with self.get_connection() as conn:
            conn.execute(f"UPDATE agents SET {', '.join(fields)} WHERE id = ?", tuple(values))
            conn.commit()
        return self.get_agent(agent_id)

    def delete_agent(self, agent_id):
        with self.get_connection() as conn:
            conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
            conn.commit()

    # --- Memory Helpers ---
    def get_memories(self, agent_id, limit=12):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM memories 
                WHERE agentId = ? 
                ORDER BY createdAt DESC, id DESC 
                LIMIT ?
            """, (agent_id, limit)).fetchall()
            memories = [dict(row) for row in rows]
            memories.reverse()
            return memories

    def add_memory(self, agent_id, role, content):
        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO memories (agentId, role, content) 
                VALUES (?, ?, ?)
            """, (agent_id, role, content))
            conn.commit()

    # --- Long-Term Memory Helpers ---
    def get_long_term_memories(self, agent_id, limit=20):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM long_term_memories
                WHERE agentId = ?
                ORDER BY createdAt DESC, id DESC
                LIMIT ?
            """, (agent_id, limit)).fetchall()
            return [dict(row) for row in rows]

    def add_long_term_memory(self, agent_id, content):
        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO long_term_memories (agentId, content)
                VALUES (?, ?)
            """, (agent_id, content))
            conn.commit()

    def update_long_term_memory(self, memory_id, content):
        with self.get_connection() as conn:
            conn.execute("""
                UPDATE long_term_memories
                SET content = ?
                WHERE id = ?
            """, (content, memory_id))
            conn.commit()

    def delete_long_term_memory(self, memory_id):
        with self.get_connection() as conn:
            conn.execute("DELETE FROM long_term_memories WHERE id = ?", (memory_id,))
            conn.commit()

    # --- Episodic Memory Helpers ---
    def get_episodic_memories(self, agent_id, limit=10):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM episodic_memories
                WHERE agentId = ?
                ORDER BY createdAt DESC, id DESC
                LIMIT ?
            """, (agent_id, limit)).fetchall()
            return [dict(row) for row in rows]

    def add_episodic_memory(self, agent_id, content, summary):
        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO episodic_memories (agentId, content, summary)
                VALUES (?, ?, ?)
            """, (agent_id, content, summary))
            conn.commit()

    def delete_episodic_memory(self, memory_id):
        with self.get_connection() as conn:
            conn.execute("DELETE FROM episodic_memories WHERE id = ?", (memory_id,))
            conn.commit()

    def get_last_episodic_memory_timestamp(self, agent_id):
        with self.get_connection() as conn:
            row = conn.execute("""
                SELECT createdAt FROM episodic_memories
                WHERE agentId = ?
                ORDER BY createdAt DESC
                LIMIT 1
            """, (agent_id,)).fetchone()
            return row["createdAt"] if row else None

    def get_memories_since(self, agent_id, timestamp):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM memories
                WHERE agentId = ? AND createdAt > ?
                ORDER BY createdAt ASC
            """, (agent_id, timestamp)).fetchall()
            return [dict(row) for row in rows]

    def clear_short_term_memories(self, agent_id):
        with self.get_connection() as conn:
            conn.execute("DELETE FROM memories WHERE agentId = ?", (agent_id,))
            conn.commit()

    def clear_all_memories(self, agent_id):
        with self.get_connection() as conn:
            conn.execute("DELETE FROM memories WHERE agentId = ?", (agent_id,))
            conn.execute("DELETE FROM long_term_memories WHERE agentId = ?", (agent_id,))
            conn.execute("DELETE FROM episodic_memories WHERE agentId = ?", (agent_id,))
            conn.commit()

    # --- Task and DAG Orchestration Helpers ---
    def create_task(self, agent_id, title, description, parent_id=None):
        with self.get_connection() as conn:
            cursor = conn.execute("""
                INSERT INTO tasks (agentId, parentId, title, description, status)
                VALUES (?, ?, ?, ?, 'pending')
            """, (agent_id, parent_id, title, description))
            conn.commit()
            return cursor.lastrowid

    def get_task(self, task_id):
        with self.get_connection() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row else None

    def get_agent_tasks(self, agent_id):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM tasks
                WHERE agentId = ?
                ORDER BY createdAt DESC
            """, (agent_id,)).fetchall()
            return [dict(row) for row in rows]

    def get_sub_tasks(self, parent_id):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM tasks
                WHERE parentId = ?
                ORDER BY id ASC
            """, (parent_id,)).fetchall()
            return [dict(row) for row in rows]

    def update_task_status(self, task_id, status):
        with self.get_connection() as conn:
            conn.execute("""
                UPDATE tasks
                SET status = ?, updatedAt = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (status, task_id))
            conn.commit()

    def add_task_dependency(self, task_id, depends_on_task_id):
        with self.get_connection() as conn:
            conn.execute("""
                INSERT OR IGNORE INTO task_dependencies (taskId, dependsOnTaskId)
                VALUES (?, ?)
            """, (task_id, depends_on_task_id))
            conn.commit()

    def get_task_dependencies(self, task_id):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT dependsOnTaskId FROM task_dependencies
                WHERE taskId = ?
            """, (task_id,)).fetchall()
            return [row["dependsOnTaskId"] for row in rows]

    def add_task_log(self, task_id, log_type, message):
        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO task_logs (taskId, logType, message)
                VALUES (?, ?, ?)
            """, (task_id, log_type, message))
            conn.commit()

    def get_task_logs(self, task_id):
        with self.get_connection() as conn:
            rows = conn.execute("""
                SELECT * FROM task_logs
                WHERE taskId = ?
                ORDER BY createdAt ASC, id ASC
            """, (task_id,)).fetchall()
            return [dict(row) for row in rows]

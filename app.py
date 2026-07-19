from flask import Flask, render_template, request, jsonify, redirect, url_for
import asyncio
import time
import db
import bot
import os

app = Flask(__name__)
database = db.Database()

_edgetts_voices_cache = None
_edgetts_voices_cache_time = 0
_EDGETTS_CACHE_TTL = 3600

# Prepopulate default agent if database is empty
def prepopulate_defaults():
    agents = database.get_agents()
    if not agents:
        database.create_agent(
            name="Gramps",
            systemPrompt="You are Gramps, a wise and warm grandfather figure who leans back in a rocking chair, crinkling your eyes, telling stories and giving friendly advice.",
            discordToken="",
            llmProvider="openrouter",
            llmModel="google/gemini-flash-1.5",
            voiceProvider="fishaudio",
            voiceId="01a15e0caa5e4bad9edb2574dfaecff4" # Default Fish Audio voice model reference
        )

prepopulate_defaults()

@app.route("/")
def index():
    settings = database.get_settings()
    agents = database.get_agents()
    
    # Enrich agents with dynamic thread statuses
    enriched_agents = []
    for agent in agents:
        status = bot.get_bot_status(agent["id"])
        error = bot.get_bot_error(agent["id"])
        enriched_agents.append({
            **agent,
            "status": status,
            "error": error
        })
        
    return render_template("index.html", settings=settings, agents=enriched_agents)

@app.route("/api/settings", methods=["POST"])
def save_settings():
    try:
        data = request.form
        for key in ["OPENROUTER_API_KEY", "FISHAUDIO_API_KEY", "OLLAMA_URL", "XTTS_URL", "AUTONOMOUS_DIALOGUE"]:
            if key in data:
                database.set_setting(key, data[key])
        return redirect(url_for("index"))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/new", methods=["POST"])
def new_agent():
    try:
        name = request.form.get("name")
        system_prompt = request.form.get("systemPrompt")
        discord_token = request.form.get("discordToken")
        llm_provider = request.form.get("llmProvider", "openrouter")
        llm_model = request.form.get("llmModel")
        voice_provider = request.form.get("voiceProvider", "none")
        voice_id = request.form.get("voiceId")

        database.create_agent(
            name=name,
            systemPrompt=system_prompt,
            discordToken=discord_token,
            llmProvider=llm_provider,
            llmModel=llm_model,
            voiceProvider=voice_provider,
            voiceId=voice_id
        )
        return redirect(url_for("index"))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/edit", methods=["POST"])
def edit_agent(agent_id):
    try:
        discord_token = request.form.get("discordToken")
        data = {
            "name": request.form.get("name"),
            "systemPrompt": request.form.get("systemPrompt"),
            "llmProvider": request.form.get("llmProvider"),
            "llmModel": request.form.get("llmModel"),
            "voiceProvider": request.form.get("voiceProvider"),
            "voiceId": request.form.get("voiceId")
        }
        if discord_token:  # Only update token if a new one is provided
            data["discordToken"] = discord_token
        database.update_agent(agent_id, data)
        return redirect(url_for("index"))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/delete", methods=["POST"])
def delete_agent(agent_id):
    try:
        # Stop bot thread first
        bot.stop_agent(agent_id)
        database.delete_agent(agent_id)
        return redirect(url_for("index"))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/toggle", methods=["POST"])
def toggle_agent(agent_id):
    try:
        current_status = bot.get_bot_status(agent_id)
        if current_status == "online" or current_status == "connecting" or current_status == "error":
            bot.stop_agent(agent_id)
            new_status = "offline"
        else:
            bot.start_agent(agent_id, database)
            new_status = "connecting"
        return jsonify({"status": new_status})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/voices/edgetts", methods=["GET"])
def get_edgetts_voices():
    global _edgetts_voices_cache, _edgetts_voices_cache_time
    try:
        now = time.time()
        if _edgetts_voices_cache is None or (now - _edgetts_voices_cache_time) > _EDGETTS_CACHE_TTL:
            import edge_tts
            raw_voices = asyncio.run(edge_tts.list_voices())
            _edgetts_voices_cache = [
                {
                    "shortName": v["ShortName"],
                    "friendlyName": v.get("FriendlyName", v["ShortName"]),
                    "gender": v.get("Gender", ""),
                    "locale": v.get("Locale", ""),
                }
                for v in raw_voices
            ]
            _edgetts_voices_cache_time = now
        return jsonify(_edgetts_voices_cache)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/status", methods=["GET"])
def get_agents_status():
    try:
        agents = database.get_agents()
        status_data = {}
        for agent in agents:
            agent_id = agent["id"]
            status = bot.get_bot_status(agent_id)
            error = bot.get_bot_error(agent_id)
            channels = []
            current_channel_id = None
            
            if status == "online":
                channels = bot.get_voice_channels_for_bot(agent_id)
                current_channel_id = bot.get_active_voice_channel_for_bot(agent_id)
                
            status_data[agent_id] = {
                "status": status,
                "error": error,
                "channels": channels,
                "currentChannelId": current_channel_id
            }
        return jsonify(status_data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/voice/join", methods=["POST"])
def voice_join(agent_id):
    try:
        body = request.json or {}
        guild_id = body.get("guildId")
        channel_id = body.get("channelId")
        if not guild_id or not channel_id:
            return jsonify({"error": "guildId and channelId are required"}), 400
        
        bot.join_voice_channel_for_bot(agent_id, guild_id, channel_id)
        return jsonify({"success": True, "currentChannelId": channel_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/voice/leave", methods=["POST"])
def voice_leave(agent_id):
    try:
        body = request.json or {}
        guild_id = body.get("guildId")
        if not guild_id:
            return jsonify({"error": "guildId is required"}), 400
        
        bot.leave_voice_channel_for_bot(agent_id, guild_id)
        return jsonify({"success": True, "currentChannelId": None})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/voice/trigger", methods=["POST"])
def voice_trigger(agent_id):
    try:
        body = request.json or {}
        channel_id = body.get("channelId")
        prompt = body.get("prompt", "Hello! Let's chat.")
        if not channel_id:
            return jsonify({"error": "channelId is required"}), 400
            
        thread = bot.active_threads.get(agent_id)
        if not thread or not thread.client or not thread.client.is_ready():
            return jsonify({"error": "Bot is not ready or is offline."}), 400
            
        channel = thread.client.get_channel(int(channel_id))
        if not channel:
            return jsonify({"error": "Voice channel not found in cache."}), 400
            
        import asyncio
        asyncio.run_coroutine_threadsafe(
            thread.respond_to_autonomous_dialogue("User", prompt, channel),
            thread.loop
        )
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- Memory Management APIs ---

@app.route("/api/agents/<agent_id>/memory", methods=["GET"])
def get_agent_memory(agent_id):
    try:
        stm = database.get_memories(agent_id, limit=50)
        ltm = database.get_long_term_memories(agent_id, limit=50)
        em = database.get_episodic_memories(agent_id, limit=50)
        return jsonify({
            "shortTerm": stm,
            "longTerm": ltm,
            "episodic": em
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/memory/long-term", methods=["POST"])
def add_agent_long_term_memory(agent_id):
    try:
        body = request.json or {}
        content = body.get("content") or request.form.get("content")
        if not content or not content.strip():
            return jsonify({"error": "Content cannot be empty"}), 400
        
        database.add_long_term_memory(agent_id, content.strip())
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/memory/long-term/<memory_id>/edit", methods=["POST"])
def edit_long_term_memory(memory_id):
    try:
        body = request.json or {}
        content = body.get("content") or request.form.get("content")
        if not content or not content.strip():
            return jsonify({"error": "Content cannot be empty"}), 400
        
        database.update_long_term_memory(int(memory_id), content.strip())
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/memory/long-term/<memory_id>/delete", methods=["POST"])
def delete_long_term_memory(memory_id):
    try:
        database.delete_long_term_memory(int(memory_id))
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/memory/episodic/<memory_id>/delete", methods=["POST"])
def delete_episodic_memory(memory_id):
    try:
        database.delete_episodic_memory(int(memory_id))
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/memory/short-term/clear", methods=["POST"])
def clear_agent_short_term_memory(agent_id):
    try:
        database.clear_short_term_memories(agent_id)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/memory/clear-all", methods=["POST"])
def clear_agent_all_memories(agent_id):
    try:
        database.clear_all_memories(agent_id)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/tasks/new", methods=["POST"])
def create_agent_task(agent_id):
    try:
        body = request.json or {}
        title = body.get("title") or request.form.get("title")
        description = body.get("description") or request.form.get("description")
        
        if not title or not title.strip():
            return jsonify({"error": "Title cannot be empty"}), 400
            
        task_id = database.create_task(agent_id, title.strip(), (description or "").strip())
        return jsonify({"success": True, "taskId": task_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/agents/<agent_id>/tasks", methods=["GET"])
def get_agent_tasks(agent_id):
    try:
        tasks = database.get_agent_tasks(agent_id)
        main_tasks = [t for t in tasks if t.get("parentId") is None]
        return jsonify(main_tasks)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/tasks/<task_id>/subtasks", methods=["GET"])
def get_task_subtasks(task_id):
    try:
        subtasks = database.get_sub_tasks(int(task_id))
        for sub in subtasks:
            sub["dependencies"] = database.get_task_dependencies(sub["id"])
        return jsonify(subtasks)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/tasks/<task_id>/logs", methods=["GET"])
def get_task_logs(task_id):
    try:
        logs = database.get_task_logs(int(task_id))
        return jsonify(logs)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)

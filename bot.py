import discord
import asyncio
import aiohttp
import threading
import os
import re
import traceback
from datetime import datetime

from tts_timing import TtsTimer, wait_for_playback_start
from tts_edgetts import EdgeTtsStreamSource

# Voice TTS limits — synthesis time scales ~linearly with character count
TTS_MAX_CHARS = 450
TTS_TRUNCATION_SUFFIX = " I've posted the full details in chat."


def build_voice_mode_instructions(max_chars=TTS_MAX_CHARS):
    return (
        f"\n\n[VOICE CHAT MODE — CRITICAL]:"
        f"\nThe user is in a Discord voice channel. Your reply is spoken aloud AND posted as text."
        f"\n- Keep the spoken part brief: 2-4 short sentences, under {max_chars} characters."
        f"\n- Lead with the direct answer. Be conversational, not lecture-like."
        f"\n- Put lists, code, numbers, and step-by-step detail in the same message — they are readable in text but keep the opening lines short for voice."
        f"\n- Avoid markdown, bullet points, and code blocks in your opening sentences."
    )

# Global dictionaries to track runtime bot states
bot_statuses = {}  # agent_id -> "offline" | "connecting" | "online" | "error"
bot_errors = {}    # agent_id -> error message string
active_threads = {} # agent_id -> DiscordBotThread instance

class ChannelTurnLock:
    def __init__(self):
        self.lock_owner = None
        self.interrupted_queue = []
        self.last_speaker_id = None

channel_locks = {}

def get_channel_lock(channel_id):
    if channel_id not in channel_locks:
        channel_locks[channel_id] = ChannelTurnLock()
    return channel_locks[channel_id]

class DiscordBotThread(threading.Thread):
    def __init__(self, agent_id, db):
        super().__init__()
        self.agent_id = agent_id
        self.db = db
        self.loop = None
        self.client = None
        self.running = False
        self.manual_guild_connections = set() # guild_id values where bot was manually joined
        self.is_speaking = False
        self.current_voice_channel_id = None

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.running = True
        
        bot_statuses[self.agent_id] = "connecting"
        bot_errors.pop(self.agent_id, None)
        
        try:
            self.loop.run_until_complete(self.start_bot())
        except Exception as e:
            print(f"[Harness] Thread execution failed: {e}")
            bot_statuses[self.agent_id] = "error"
            bot_errors[self.agent_id] = str(e)
        finally:
            try:
                # Retrieve and cancel all remaining tasks in the loop
                pending = asyncio.all_tasks(self.loop)
                if pending:
                    for task in pending:
                        task.cancel()
                    # Allow cancelled tasks to complete their cleanup in the loop
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception as clean_err:
                print(f"[Harness] Error cleaning up pending tasks: {clean_err}")
            finally:
                try:
                    self.loop.close()
                except Exception:
                    pass
                self.running = False

    async def start_bot(self):
        agent_data = self.db.get_agent(self.agent_id)
        if not agent_data or not agent_data.get("discordToken"):
            bot_statuses[self.agent_id] = "error"
            bot_errors[self.agent_id] = "Agent not found or lacks Discord token."
            return

        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.voice_states = True

        self.client = discord.Client(intents=intents)
        client = self.client

        @client.event
        async def on_ready():
            print(f"[Harness] Bot logged in as {client.user}")
            bot_statuses[self.agent_id] = "online"
            bot_errors.pop(self.agent_id, None)
            await client.change_presence(activity=discord.Game(name="Autonomous Mode"))
            asyncio.create_task(self.task_poller())

        @client.event
        async def on_message(message):
            if message.author.id == client.user.id:
                return

            is_mentioned = client.user in message.mentions
            if is_mentioned:
                # Fetch fresh agent config to prevent stale closure settings
                db_agent = self.db.get_agent(self.agent_id)
                if not db_agent:
                    return

                # Check if voice is active
                voice_state = message.author.voice if message.author else None
                voice_client = discord.utils.get(client.voice_clients, guild=message.guild) if message.guild else None
                user_voice_channel = voice_state.channel if voice_state else None
                bot_is_connected = voice_client and voice_client.is_connected()
                
                voice_channel = None
                if db_agent.get("voiceProvider") != "none" and (user_voice_channel or bot_is_connected):
                    voice_channel = user_voice_channel or voice_client.channel

                if voice_channel:
                    lock = get_channel_lock(voice_channel.id)
                    if lock.lock_owner is not None:
                        if lock.lock_owner != self.agent_id:
                            if self.agent_id not in lock.interrupted_queue:
                                lock.interrupted_queue.append(self.agent_id)
                                print(f"[TurnLock] User interjected to {db_agent['name']}. Added to queue: {lock.interrupted_queue}")
                        else:
                            print(f"[TurnLock] Bot {db_agent['name']} is already speaking/generating. Ignoring duplicate mention.")
                        return
                    else:
                        lock.lock_owner = self.agent_id
                        print(f"[TurnLock] Bot {db_agent['name']} acquired lock for channel {voice_channel.id}")
                    # Pre-connect to voice while the LLM is thinking
                    asyncio.create_task(self._ensure_voice_connected(voice_channel))

                try:
                    await message.channel.typing()
                except:
                    pass

                try:
                    # 0. Check for session break and episodic consolidation
                    last_memories = self.db.get_memories(self.agent_id, limit=1)
                    if last_memories:
                        last_mem = last_memories[0]
                        try:
                            last_time = datetime.strptime(last_mem['createdAt'], "%Y-%m-%d %H:%M:%S")
                            current_time = datetime.utcnow()
                            if (current_time - last_time).total_seconds() > 600:  # 10 minutes
                                last_ep_time = self.db.get_last_episodic_memory_timestamp(self.agent_id)
                                if last_ep_time:
                                    mems_to_sum = self.db.get_memories_since(self.agent_id, last_ep_time)
                                else:
                                    mems_to_sum = self.db.get_memories(self.agent_id, limit=100)

                                if len(mems_to_sum) >= 4:
                                    conv_text = self.format_conversation_history(mems_to_sum, db_agent.get("name", "Assistant"))
                                    summary = await self.generate_episodic_summary(db_agent, conv_text)
                                    if summary:
                                        self.db.add_episodic_memory(self.agent_id, conv_text, summary)
                        except Exception as ep_err:
                            print(f"[Memory] Failed to consolidate episodic memory: {ep_err}")
                            traceback.print_exc()

                    # 1. Fetch memory history
                    memories = self.db.get_memories(self.agent_id, limit=12)
                    history_text = self.format_conversation_history(memories, db_agent.get("name", "Assistant"))

                    clean_content = re.sub(r'<@!?\d+>', '', message.content).strip()
                    author_name = message.author.name
                    prompt_text = f"[{author_name}]: {clean_content}"
                    
                    # Store user prompt in DB
                    self.db.add_memory(self.agent_id, "user", f"{author_name}: {clean_content}")

                    e2e_timer = None
                    if db_agent.get("voiceProvider") != "none":
                        e2e_timer = TtsTimer(
                            self.agent_id, db_agent.get("voiceProvider"), 0, label="e2e"
                        )

                    # 2. Call LLM
                    in_voice_mode = voice_channel is not None
                    response_text = await self.call_llm_with_tools(
                        db_agent, prompt_text, history_text, voice_mode=in_voice_mode
                    )
                    if e2e_timer:
                        e2e_timer.text_len = len(response_text)
                        e2e_timer.mark("llm_done")
                    response_text = re.sub(r'<[^>]+>', '', response_text).strip()
                    
                    # Define dynamic summary retriever
                    async def get_summary(orig_response, already_stored=False):
                        if not already_stored:
                            self.db.add_memory(self.agent_id, "assistant", orig_response)
                        limit_prompt = "Okay, now summarize this because you hit a character limit. Your summary must be under 1800 characters."
                        self.db.add_memory(self.agent_id, "user", f"System: {limit_prompt}")
                        # Re-fetch memories
                        mems = self.db.get_memories(self.agent_id, limit=12)
                        hist = self.format_conversation_history(mems, db_agent.get("name", "Assistant"))
                        p_text = f"[System]: {limit_prompt}"
                        # Call LLM
                        sum_response = await self.call_llm(db_agent, p_text, hist)
                        self.db.add_memory(self.agent_id, "assistant", sum_response)
                        return sum_response

                    clean_text_for_discord = re.sub(r'\[[^\]]+\]', '', response_text).strip()
                    
                    if len(clean_text_for_discord) > 2000:
                        print(f"[Harness] Response length ({len(clean_text_for_discord)}) exceeds Discord limit. Requesting summary...")
                        response_text = await get_summary(response_text, already_stored=False)
                        clean_text_for_discord = re.sub(r'\[[^\]]+\]', '', response_text).strip()
                    else:
                        self.db.add_memory(self.agent_id, "assistant", response_text)

                    # Trigger long-term memory consolidation asynchronously (non-blocking) using the final text
                    asyncio.create_task(self.consolidate_long_term_memory_async(db_agent, clean_content, response_text, user_name=author_name))

                    # 3. Send text reply first, then start voice (avoids event-loop contention)
                    try:
                        await message.reply(clean_text_for_discord or response_text)
                    except discord.HTTPException as http_err:
                        if http_err.code == 50035 or "2000" in str(http_err):
                            print(f"[Harness] Discord send failed (HTTP {http_err.code}). Attempting summary fallback...")
                            response_text = await get_summary(response_text, already_stored=True)
                            clean_text_for_discord = re.sub(r'\[[^\]]+\]', '', response_text).strip()
                            await message.reply(clean_text_for_discord or response_text)
                        else:
                            raise http_err

                    if e2e_timer:
                        e2e_timer.mark("discord_reply_done")

                    # Use voice channel from mention time; re-check if user joined while LLM ran
                    target_channel = voice_channel
                    if not target_channel and db_agent.get("voiceProvider") != "none":
                        voice_state = message.author.voice
                        voice_client = discord.utils.get(client.voice_clients, guild=message.guild)
                        user_voice_channel = voice_state.channel if voice_state else None
                        bot_is_connected = voice_client and voice_client.is_connected()
                        if user_voice_channel or bot_is_connected:
                            target_channel = user_voice_channel or voice_client.channel

                    if db_agent.get("voiceProvider") != "none" and target_channel:
                        tts_text = self.prepare_text_for_tts(
                            response_text, db_agent.get("voiceProvider")
                        )
                        print(f"[Voice] Starting playback in #{target_channel.name} ({db_agent.get('voiceProvider')})")
                        try:
                            await self.play_voice_tts(
                                db_agent, tts_text, target_channel,
                                e2e_timer=e2e_timer, text_prepared=True
                            )
                        except Exception as v_err:
                            traceback.print_exc()
                            bot_errors[self.agent_id] = f"Voice error: {v_err}"
                            self._release_turn_lock(target_channel.id)
                            try:
                                await message.reply(f"⚠️ **Voice playback failed:** {v_err}")
                            except Exception:
                                pass
                    elif voice_channel:
                        print("[Voice] Skipped playback — voice channel no longer available after reply")
                        self._release_turn_lock(voice_channel.id)
                    elif db_agent.get("voiceProvider") != "none":
                        print("[Voice] Skipped — join a voice channel and @mention the bot to hear audio")

                except Exception as err:
                    traceback.print_exc()
                    bot_errors[self.agent_id] = str(err)
                    await message.reply(f"⚠️ **Error processing response:** {err}")
                    if voice_channel:
                        self._release_turn_lock(voice_channel.id)

        # Start connection
        try:
            await client.start(agent_data["discordToken"])
        except Exception as e:
            bot_statuses[self.agent_id] = "error"
            bot_errors[self.agent_id] = str(e)
            raise e

    def format_conversation_history(self, memories, agent_name):
        lines = []
        for m in memories:
            role = m["role"]
            content = m["content"]
            if role == "assistant":
                lines.append(f"[{agent_name}]: {content}")
            else:
                if ":" in content:
                    speaker, msg = content.split(":", 1)
                    lines.append(f"[{speaker.strip()}]: {msg.strip()}")
                else:
                    lines.append(f"[User]: {content}")
        return "\n".join(lines)

    async def call_llm_with_tools(self, agent_data, prompt, history, voice_mode=False):
        import tools
        import re
        
        # --- Executioner Pass (Task Focus Classifier) ---
        try:
            tasks = self.db.get_agent_tasks(self.agent_id)
            active_tasks = [t for t in tasks if t["status"] in ("pending", "in_progress")]
            if active_tasks:
                # Find the most specific active task (prefer sub-tasks with parentId first)
                sub_tasks = [t for t in active_tasks if t["parentId"] is not None]
                active_task = sub_tasks[-1] if sub_tasks else active_tasks[-1]
                
                class_prompt = (
                    "You are a task monitoring classifier. Analyze the following conversation context and decide if the bots are currently focusing on executing "
                    f"the active task: '{active_task['title']}' - '{active_task['description']}'.\n\n"
                    f"Conversation History:\n{history}\n\n"
                    f"Latest Message: {prompt}\n\n"
                    "Are the bots actively working on, planning technical steps, debugging, writing files, running commands, or discussing the execution of this task? "
                    "If they are on track and executing, reply ONLY 'YES'. "
                    "If they are off-topic, chatting idly about unrelated things, or not starting/continuing the execution when they should be, reply ONLY 'NO'."
                )
                
                class_res = await self.call_llm_raw(agent_data, class_prompt, "You are a task execution classifier.")
                class_res_clean = class_res.strip().upper()
                
                if "NO" in class_res_clean:
                    print(f"[ExecutionerPass] Bots are off-task. Nudging to execute: '{active_task['title']}'")
                    # Append system nudge to the prompt
                    prompt += (
                        f"\n\n[SYSTEM DIRECTIVE]: You must focus on executing the active task immediately: '{active_task['title']}' ({active_task['description']}). "
                        "Stop off-topic chitchat. Use your available tools (file_write, run_command, web_search, file_read, web_fetch) to start the process and write the necessary files/code."
                    )
                    # Add log to task
                    self.db.add_task_log(active_task["id"], "system", "[ExecutionerPass] Detected off-track conversation. Nudged bot to execute.")
        except Exception as class_err:
            print(f"[ExecutionerPass] Classifier check failed: {class_err}")
            traceback.print_exc()

        available_tools = {
            "web_search": tools.web_search,
            "web_fetch": tools.web_fetch,
            "file_read": tools.file_read,
            "file_write": tools.file_write,
            "run_command": tools.run_command
        }
        
        tools_desc = (
            "- web_search(query): Searches the web for information and returns snippets.\n"
            "- web_fetch(url): Fetches the raw readable text content of a webpage.\n"
            "- file_read(filepath): Reads a file inside the companion workspace.\n"
            "- file_write(filepath, content): Writes or edits code or text to a file inside the workspace. Format input as 'filepath' on the first line, then the full content on subsequent lines.\n"
            "- run_command(command): Executes a command inside the companion workspace.\n"
        )
        
        # Extract the current speaker from the prompt (which is formatted as '[SpeakerName]: message')
        current_speaker = "User"
        match = re.match(r"^\[([^\]]+)\]:", prompt)
        if match:
            current_speaker = match.group(1)

        system_prompt = agent_data.get("systemPrompt") or "You are a helpful Discord bot."
        
        # Inject conversation format guidelines
        system_prompt += (
            f"\n\n[CONVERSATION FORMAT]:"
            f"\nYou are participating in a group chat. The history is formatted as '[SpeakerName]: message'."
            f"\nYou must respond as yourself ({agent_data.get('name')})."
            f"\nDo NOT prefix your response with your own name (e.g. do not write '[{agent_data.get('name')}]: response'), just write your response directly."
            f"\n- You are currently responding to {current_speaker}."
            f"\n- There are multiple users in this conversation. Make sure you address {current_speaker} appropriately by name when speaking to them and do not confuse them with other users from the history."
            f"\n- Look at the '[SpeakerName]:' prefixes in the history to understand who said what. If {current_speaker} asks about what you and someone else were talking about, reference that other user by name."
        )

        # Retrieve and inject Long-Term Memories
        try:
            lt_memories = self.db.get_long_term_memories(self.agent_id, limit=20)
            if lt_memories:
                facts_list = "\n".join([f"- {m['content']}" for m in lt_memories])
                system_prompt += (
                    f"\n\n[LONG-TERM MEMORY (Key Facts to remember about the User/yourself)]:\n{facts_list}"
                )
        except Exception as e:
            print(f"[Memory] Error loading long-term memory for LLM: {e}")

        # Retrieve and inject Episodic Memories
        try:
            ep_memories = self.db.get_episodic_memories(self.agent_id, limit=5)
            if ep_memories:
                episodes_list = "\n".join([f"- {m['createdAt'][:10]}: {m['summary']}" for m in ep_memories])
                system_prompt += (
                    f"\n\n[EPISODIC MEMORY (Summary of past conversation sessions)]:\n{episodes_list}"
                )
        except Exception as e:
            print(f"[Memory] Error loading episodic memory for LLM: {e}")

        # Inject Fish Audio emotional tags system prompt instructions
        if agent_data.get("voiceProvider") == "fishaudio":
            system_prompt += "\n\nCRITICAL TTS MARKUP INSTRUCTION: You are connected to a Fish Audio TTS engine that supports emotional markup cues. You MUST inject descriptive emotional markers inside square brackets at the start of sentences or phrases to guide your voice tone (e.g. [happy], [excited], [sad], [whisper], [sigh], [gasp], [soft voice], [angry], [laughing nervously], [screaming], [proud]). Put them immediately before the words they apply to. Do NOT use them in every single sentence, only when expressing actual emotion. Keep tags concise and inside square brackets."

        if voice_mode:
            system_prompt += build_voice_mode_instructions()

        # Inject ReAct search, coding, and command execution capabilities
        system_prompt += (
            f"\n\n[INTERNET SEARCH, CODING & PROJECT MANAGEMENT CAPABILITIES]:"
            f"\nYou have access to search the internet, read and write code files, and run commands inside the workspace to build and manage projects autonomously."
            f"\nIf you are asked to work on a task, write code, debug issues, or execute commands, use the tools below to accomplish it step-by-step."
            f"\nYou can run search, coding, and command tools iteratively. For example: search the web, write a code file, run a compiler command, read any error log, edit the code file, and run it again until it works."
            f"\n\nAvailable Tools:\n{tools_desc}"
            f"\nYou MUST format your reasoning and actions strictly as follows:"
            f"\nThought: Your reasoning about what to search, code, or execute next."
            f"\nAction: The tool name to invoke (must be one of: web_search, web_fetch, file_read, file_write, run_command) or 'none' if you have the final answer and are ready to give the final response to the user."
            f"\nAction Input: The exact arguments for the tool (e.g. the search query, url, filepath, or command string. For file_write, provide the target filepath on the first line, then the full content on subsequent lines)."
            f"\nFinal Answer: Your final response to the user (only if Action is 'none')."
            f"\n\nNotes:"
            f"\n- If you don't need to perform any actions (e.g. for general greetings or conversations), just output 'Action: none' and write your response in 'Final Answer:'."
            f"\n- Always write your actual final reply to {current_speaker} in the 'Final Answer:' section. Do not prefix it with your name."
            f"\n- When you present your final answer, synthesize what you accomplished. If you want to refine, ask follow-up questions to the user or other bots so you can continue the project autonomously on the next turn."
        )

        react_history = []
        max_steps = 6
        
        for step in range(max_steps):
            history_text = "\n\n".join(react_history)
            
            # Format the prompt
            if not react_history:
                prompt_text = f"Conversation History:\n{history}\n\nLatest message: {prompt}\n\nBegin reasoning."
            else:
                prompt_text = f"Current Execution History:\n{history_text}\n\nProceed with the next step."

            try:
                response = await self.call_llm_raw(agent_data, prompt_text, system_prompt)
                
                # Parse thought, action, action_input, final_answer
                thought_match = re.search(r'Thought:(.*?)(?=Action:|Final Answer:|$)', response, re.DOTALL | re.IGNORECASE)
                action_match = re.search(r'Action:(.*?)(?=Action Input:|Final Answer:|$)', response, re.DOTALL | re.IGNORECASE)
                action_input_match = re.search(r'Action Input:(.*?)(?=Final Answer:|$)', response, re.DOTALL | re.IGNORECASE)
                final_answer_match = re.search(r'Final Answer:(.*?)$', response, re.DOTALL | re.IGNORECASE)
                
                thought = thought_match.group(1).strip() if thought_match else ""
                action = action_match.group(1).strip().lower() if action_match else "none"
                action_input = action_input_match.group(1).strip() if action_input_match else ""
                final_answer = final_answer_match.group(1).strip() if final_answer_match else ""
                
                # If the LLM returns an action, run the tool
                if action != "none" and action in available_tools:
                    tool_func = available_tools[action]
                    print(f"[ChatTool] Invoking {action} for {current_speaker} with input: {action_input}")
                    
                    if action == "file_write":
                        try:
                            import json
                            data = json.loads(action_input)
                            fpath = data.get("filepath") or data.get("path")
                            fcontent = data.get("content") or ""
                        except:
                            parts = action_input.split("\n", 1)
                            if len(parts) == 2:
                                fpath, fcontent = parts[0].strip(), parts[1]
                            else:
                                fpath, fcontent = action_input.strip(), ""
                        observation = tool_func(fpath, fcontent)
                    else:
                        if asyncio.iscoroutinefunction(tool_func):
                            observation = await tool_func(action_input)
                        else:
                            observation = tool_func(action_input)
                        
                    react_history.append(
                        f"Thought: {thought}\n"
                        f"Action: {action}\n"
                        f"Action Input: {action_input}\n"
                        f"Observation: {observation}"
                    )
                else:
                    # Final answer reached or no valid action
                    ans = final_answer or thought or response
                    # If LLM wrote raw text without headers, use the raw response
                    if not final_answer and not thought:
                        ans = response
                    return ans
            except Exception as e:
                print(f"[ChatTool] Error in tool execution step {step}: {e}")
                traceback.print_exc()
                # Fallback to standard LLM call if ReAct fails
                break
                
        # Fallback to standard LLM call
        return await self.call_llm(agent_data, prompt, history)

    async def acquire_speaking_turn(self, voice_channel_id):
        # Poll until no other bot is speaking in this channel
        while True:
            other_speaking = False
            for agent_id, thread in active_threads.items():
                if agent_id == self.agent_id:
                    continue
                if getattr(thread, "is_speaking", False) and getattr(thread, "current_voice_channel_id", None) == voice_channel_id:
                    other_speaking = True
                    break
            
            if not other_speaking:
                self.is_speaking = True
                self.current_voice_channel_id = voice_channel_id
                return True
                
            await asyncio.sleep(0.5)

    async def call_llm(self, agent_data, prompt, history, voice_mode=False):
        system_prompt = agent_data.get("systemPrompt") or "You are a helpful Discord bot."
        
        # Extract the current speaker from the prompt (which is formatted as '[SpeakerName]: message')
        current_speaker = "User"
        match = re.match(r"^\[([^\]]+)\]:", prompt)
        if match:
            current_speaker = match.group(1)

        # Inject conversation format guidelines
        system_prompt += (
            f"\n\n[CONVERSATION FORMAT]:"
            f"\nYou are participating in a group chat. The history is formatted as '[SpeakerName]: message'."
            f"\nYou must respond as yourself ({agent_data.get('name')})."
            f"\nDo NOT prefix your response with your own name (e.g. do not write '[{agent_data.get('name')}]: response'), just write your response directly."
            f"\n- You are currently responding to {current_speaker}."
            f"\n- There are multiple users in this conversation. Make sure you address {current_speaker} appropriately by name when speaking to them and do not confuse them with other users from the history."
            f"\n- Look at the '[SpeakerName]:' prefixes in the history to understand who said what. If {current_speaker} asks about what you and someone else were talking about, reference that other user by name."
        )

        # Retrieve and inject Long-Term Memories
        try:
            lt_memories = self.db.get_long_term_memories(self.agent_id, limit=20)
            if lt_memories:
                facts_list = "\n".join([f"- {m['content']}" for m in lt_memories])
                system_prompt += (
                    f"\n\n[LONG-TERM MEMORY (Key Facts to remember about the User/yourself)]:\n{facts_list}"
                )
        except Exception as e:
            print(f"[Memory] Error loading long-term memory for LLM: {e}")

        # Retrieve and inject Episodic Memories
        try:
            ep_memories = self.db.get_episodic_memories(self.agent_id, limit=5)
            if ep_memories:
                episodes_list = "\n".join([f"- {m['createdAt'][:10]}: {m['summary']}" for m in ep_memories])
                system_prompt += (
                    f"\n\n[EPISODIC MEMORY (Summary of past conversation sessions)]:\n{episodes_list}"
                )
        except Exception as e:
            print(f"[Memory] Error loading episodic memory for LLM: {e}")

        # Inject Fish Audio emotional tags system prompt instructions
        if agent_data.get("voiceProvider") == "fishaudio":
            system_prompt += "\n\nCRITICAL TTS MARKUP INSTRUCTION: You are connected to a Fish Audio TTS engine that supports emotional markup cues. You MUST inject descriptive emotional markers inside square brackets at the start of sentences or phrases to guide your voice tone (e.g. [happy], [excited], [sad], [whisper], [sigh], [gasp], [soft voice], [angry], [laughing nervously], [screaming], [proud]). Put them immediately before the words they apply to. Do NOT use them in every single sentence, only when expressing actual emotion. Keep tags concise and inside square brackets."

        if voice_mode:
            system_prompt += build_voice_mode_instructions()

        provider = agent_data.get("llmProvider", "openrouter")
        model = agent_data.get("llmModel")

        user_content = f"{history}\n{prompt}" if history else prompt

        if provider == "openrouter":
            key_setting = self.db.get_settings().get("OPENROUTER_API_KEY")
            if not key_setting:
                raise Exception("OpenRouter API key is not set in Settings.")

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key_setting}",
                "HTTP-Referer": "http://localhost:5000",
                "X-Title": "Python Companion Bot",
            }
            body = {
                "model": model or "google/gemini-flash-1.5",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}
                ]
            }
            async with aiohttp.ClientSession() as session:
                async with session.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=body) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        raise Exception(f"OpenRouter error {resp.status}: {err_text}")
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]

        elif provider == "ollama":
            ollama_url = self.db.get_settings().get("OLLAMA_URL") or "http://localhost:11434"
            body = {
                "model": model or "llama3",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}
                ],
                "stream": False,
                "options": {
                    "num_ctx": 8192,
                    "num_predict": -1,
                    "stop": ["<end_of_turn>", "<|end_of_turn|>", "<|eot_id|>", "<|im_end|>", "<|endoftext|>"]
                }
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{ollama_url}/api/chat", json=body) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        raise Exception(f"Ollama error {resp.status}: {err_text}")
                    data = await resp.json()
                    return data["message"]["content"]
        else:
            raise Exception(f"Unsupported LLM provider: {provider}")

    async def call_llm_raw(self, agent_data, prompt, system_prompt="You are a helpful assistant."):
        provider = agent_data.get("llmProvider", "openrouter")
        model = agent_data.get("llmModel")

        if provider == "openrouter":
            key_setting = self.db.get_settings().get("OPENROUTER_API_KEY")
            if not key_setting:
                raise Exception("OpenRouter API key is not set in Settings.")

            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key_setting}",
                "HTTP-Referer": "http://localhost:5000",
                "X-Title": "Python Companion Bot",
            }
            body = {
                "model": model or "google/gemini-flash-1.5",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt}
                ]
            }
            async with aiohttp.ClientSession() as session:
                async with session.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=body) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        raise Exception(f"OpenRouter error {resp.status}: {err_text}")
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]

        elif provider == "ollama":
            ollama_url = self.db.get_settings().get("OLLAMA_URL") or "http://localhost:11434"
            body = {
                "model": model or "llama3",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt}
                ],
                "stream": False,
                "options": {
                    "num_ctx": 8192,
                    "num_predict": -1,
                    "stop": ["<end_of_turn>", "<|end_of_turn|>", "<|eot_id|>", "<|im_end|>", "<|endoftext|>"]
                }
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(f"{ollama_url}/api/chat", json=body) as resp:
                    if resp.status != 200:
                        err_text = await resp.text()
                        raise Exception(f"Ollama error {resp.status}: {err_text}")
                    data = await resp.json()
                    return data["message"]["content"]
        else:
            raise Exception(f"Unsupported LLM provider: {provider}")

    async def generate_episodic_summary(self, agent_data, conversation_history):
        prompt = (
            "Summarize the key events, facts shared, and the general flow of the conversation segment below into a concise 1-2 sentence narrative. "
            "Write the summary in the third person (e.g., 'The User asked about X, and the Assistant shared details about Y'). "
            "Do not include any formatting, markdown, prefix, or suffix. Just return the summary sentences.\n\n"
            f"Conversation:\n{conversation_history}"
        )
        try:
            summary = await self.call_llm_raw(agent_data, prompt)
            return summary.strip()
        except Exception as e:
            print(f"[Memory] generate_episodic_summary failed: {e}")
            return None

    async def consolidate_long_term_memory_async(self, agent_data, user_msg, assistant_msg, user_name=None):
        try:
            existing_mems = self.db.get_long_term_memories(self.agent_id, limit=30)
            existing_text = "\n".join([f"- {m['content']}" for m in existing_mems]) if existing_mems else "None"

            speaker = user_name if user_name else "User"
            prompt = (
                "You are a memory consolidation module. Analyze the following conversation turn between a specific user and the Assistant:\n\n"
                f"{speaker}: {user_msg}\n"
                f"Assistant: {assistant_msg}\n\n"
                f"Existing Known Facts:\n{existing_text}\n\n"
                f"Extract any NEW, specific long-term facts, preferences, or details about {speaker} or the Assistant that should be remembered. "
                "Rules:\n"
                f"1. Focus only on factual information that is explicitly stated (e.g. names, birthdays, favorites, hobbies, background).\n"
                f"2. Output facts as short, simple sentences referring to the user by their name (e.g. '{speaker} has a cat named Luna'). Do not use generic pronouns like 'He', 'She', 'They', or 'the User' when you can refer to them by their name '{speaker}'.\n"
                f"3. Output each fact on a new line.\n"
                f"4. Do NOT output facts that are already in the 'Existing Known Facts' list.\n"
                f"5. If there are no new facts, output 'NONE'.\n"
                "Do not write any markdown, lists, prefixes, or explanations. Just return the raw facts or 'NONE'."
            )

            response = await self.call_llm_raw(agent_data, prompt, "You are a memory consolidation assistant.")
            response_text = response.strip()

            if response_text and response_text.upper() != "NONE":
                for line in response_text.split("\n"):
                    line = line.strip().strip("-").strip("*").strip()
                    if line and len(line) > 5 and line.upper() != "NONE":
                        self.db.add_long_term_memory(self.agent_id, line)
                        print(f"[Memory] Extracted and saved long-term memory: {line}")
        except Exception as e:
            print(f"[Memory] Failed to consolidate long-term memory: {e}")

    def clean_text_for_tts(self, text, voice_provider):
        # Remove HTML-like tags (e.g., <blockquote>, </blockquote>)
        text = re.sub(r'<[^>]+>', '', text)
        
        if voice_provider != "fishaudio":
            # Strip bracketed cues like [happy] for non-fishaudio providers
            text = re.sub(r'\[[^\]]+\]', '', text)
        
        # Remove emojis and other miscellaneous symbols (e.g. unicode symbols/emojis)
        text = re.sub(r'[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff\u2b50\u2b06\u2190-\u21ff]', '', text)
        
        # Process line-by-line formatting (markdown headers and bullet points)
        lines = []
        for line in text.split('\n'):
            line = re.sub(r'^\s*#+\s*', '', line)      # Remove markdown headers
            line = re.sub(r'^\s*[-*+•]\s+', '', line)    # Remove list bullet points
            lines.append(line)
        text = '\n'.join(lines)
        
        # Remove markdown style syntax symbols
        text = text.replace('*', '').replace('_', '').replace('~', '').replace('`', '')
        
        # Clean up whitespace and newlines
        text = re.sub(r' +', ' ', text)
        text = re.sub(r'\n+', '\n', text)
        return text.strip()

    def prepare_text_for_tts(self, text, voice_provider):
        """Clean and cap text for voice synthesis (full text still goes to Discord chat)."""
        cleaned = self.clean_text_for_tts(text, voice_provider)
        if len(cleaned) <= TTS_MAX_CHARS:
            return cleaned

        suffix = TTS_TRUNCATION_SUFFIX
        budget = TTS_MAX_CHARS - len(suffix)
        snippet = cleaned[:budget]

        for sep in (". ", "! ", "? ", "\n"):
            cut = snippet.rfind(sep)
            if cut > budget * 0.4:
                snippet = snippet[: cut + 1]
                break
        else:
            snippet = snippet.rsplit(" ", 1)[0] if " " in snippet else snippet

        result = snippet.strip() + suffix
        print(
            f"[Voice] TTS text capped {len(cleaned)} -> {len(result)} chars "
            f"(limit {TTS_MAX_CHARS})"
        )
        return result

    def _release_turn_lock(self, channel_id):
        if not channel_id:
            return
        lock = get_channel_lock(channel_id)
        if lock.lock_owner == self.agent_id:
            lock.lock_owner = None
            print(f"[TurnLock] Bot {self.agent_id} released lock for channel {channel_id}")

    async def _ensure_voice_connected(self, voice_channel):
        guild = voice_channel.guild
        voice_client = discord.utils.get(self.client.voice_clients, guild=guild)

        if not voice_client or not voice_client.is_connected():
            try:
                voice_client = await voice_channel.connect(self_mute=False, self_deaf=False)
            except discord.ClientException:
                for vc in list(self.client.voice_clients):
                    if vc.guild.id == guild.id:
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            pass
                voice_client = await voice_channel.connect(self_mute=False, self_deaf=False)
        elif voice_client.channel.id != voice_channel.id:
            try:
                await voice_client.move_to(voice_channel)
            except Exception:
                try:
                    await voice_client.disconnect(force=True)
                except Exception:
                    pass
                voice_client = await voice_channel.connect(self_mute=False, self_deaf=False)

        return voice_client

    async def _maybe_disconnect_voice(self, voice_channel, guild_id):
        """Disconnect only when the channel has no human listeners left."""
        if guild_id in self.manual_guild_connections:
            return

        await asyncio.sleep(3)

        channel = self.client.get_channel(voice_channel.id) if voice_channel else None
        if channel and any(not m.bot for m in channel.members):
            return

        voice_client = discord.utils.get(self.client.voice_clients, guild=voice_channel.guild)
        if voice_client and voice_client.is_connected() and not voice_client.is_playing():
            try:
                await voice_client.disconnect()
            except Exception:
                pass

    async def play_voice_tts(self, agent_data, text, voice_channel, e2e_timer=None, text_prepared=False):
        provider = agent_data.get("voiceProvider")
        voice_id = agent_data.get("voiceId")
        temp_file = f"temp_{self.agent_id}.mp3"

        timer = TtsTimer(self.agent_id, provider, len(text))
        if e2e_timer:
            e2e_timer.mark("tts_enter")

        if text_prepared:
            cleaned_text = text
        else:
            cleaned_text = self.clean_text_for_tts(text, provider)
        timer.mark("clean")
        if not cleaned_text:
            timer.report("skipped=empty_text")
            self._release_turn_lock(voice_channel.id)
            print("[Voice] Aborted — no speakable text after TTS cleanup")
            return

        print(f"[Voice] Synthesizing {len(cleaned_text)} chars via {provider}")

        try:
            voice_client = await self._ensure_voice_connected(voice_channel)
            timer.mark("voice_connect")
            if e2e_timer:
                e2e_timer.mark("voice_connect_done")

            await self.acquire_speaking_turn(voice_channel.id)
            timer.mark("turn_wait")

            if voice_client.is_playing():
                voice_client.stop()

            stream_source = None
            playback_mode = "file"

            if provider == "edgetts":
                import edge_tts
                voice = voice_id or "en-US-GuyNeural"
                print(f"[Voice] EdgeTTS streaming {len(cleaned_text)} chars (voice={voice})")
                stream_source = EdgeTtsStreamSource(
                    cleaned_text, voice, timer=timer, e2e_timer=e2e_timer
                )
                timer.mark("stream_started")
                has_pcm = await asyncio.to_thread(stream_source.wait_for_pcm, 8.0)
                if has_pcm and not stream_source.feed_error and stream_source.bytes_fed > 0:
                    audio_source = stream_source
                    playback_mode = "stream"
                    timer.mark("stream_pcm_ready")
                    print("[Voice] EdgeTTS stream ready — playing")
                else:
                    print("[EdgeTTS] Stream failed or timed out — falling back to file save")
                    stream_source.cleanup()
                    stream_source = None
                    await edge_tts.Communicate(cleaned_text, voice).save(temp_file)
                    if not os.path.exists(temp_file) or os.path.getsize(temp_file) < 100:
                        raise Exception("EdgeTTS produced an empty audio file")
                    timer.mark("synthesize_fallback")
                    if e2e_timer:
                        e2e_timer.mark("synthesize_done")
                    audio_source = discord.FFmpegPCMAudio(temp_file)

            elif provider == "fishaudio":
                fish_key = self.db.get_settings().get("FISHAUDIO_API_KEY")
                if not fish_key:
                    raise Exception("Fish Audio API key is not set in Settings.")

                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {fish_key}",
                    "model": "s2.1-pro-free"
                }
                body = {
                    "text": cleaned_text,
                    "reference_id": voice_id or "",
                    "format": "mp3"
                }
                async with aiohttp.ClientSession() as session:
                    async with session.post("https://api.fish.audio/v1/tts", headers=headers, json=body) as resp:
                        if resp.status != 200:
                            err_text = await resp.text()
                            raise Exception(f"Fish Audio API error {resp.status}: {err_text}")
                        audio_data = await resp.read()
                with open(temp_file, "wb") as f:
                    f.write(audio_data)
                timer.mark("synthesize")
                if e2e_timer:
                    e2e_timer.mark("synthesize_done")
                audio_source = discord.FFmpegPCMAudio(temp_file)

            elif provider == "xtts":
                xtts_url = self.db.get_settings().get("XTTS_URL") or "http://localhost:5021"
                body = {
                    "text": cleaned_text,
                    "voice": voice_id or "female.wav"
                }
                async with aiohttp.ClientSession() as session:
                    async with session.post(f"{xtts_url}/api/tts", json=body) as resp:
                        if resp.status != 200:
                            err_text = await resp.text()
                            raise Exception(f"Local XTTS API error {resp.status}: {err_text}")
                        audio_data = await resp.read()
                with open(temp_file, "wb") as f:
                    f.write(audio_data)
                timer.mark("synthesize")
                if e2e_timer:
                    e2e_timer.mark("synthesize_done")
                audio_source = discord.FFmpegPCMAudio(temp_file)

            else:
                timer.report("skipped=unknown_provider")
                self._release_turn_lock(voice_channel.id)
                return

            guild = voice_channel.guild

            def clean_temp(error):
                self.is_speaking = False
                self.current_voice_channel_id = None

                if error:
                    print(f"[Harness] Voice player completion error: {error}")
                if stream_source:
                    stream_source.cleanup()
                try:
                    if os.path.exists(temp_file):
                        os.remove(temp_file)
                except Exception as d_err:
                    print(f"[Harness] Temp file cleanup error: {d_err}")

                if voice_channel:
                    lock = get_channel_lock(voice_channel.id)
                    if lock.lock_owner == self.agent_id:
                        lock.lock_owner = None
                        lock.last_speaker_id = self.agent_id
                        print(f"[TurnLock] Bot {self.agent_id} released lock for channel {voice_channel.id}")

                asyncio.run_coroutine_threadsafe(
                    self._maybe_disconnect_voice(voice_channel, guild.id), self.loop
                )
                asyncio.run_coroutine_threadsafe(
                    self.handle_post_speak_dialogue(voice_channel, cleaned_text), self.loop
                )

            voice_client.play(audio_source, after=clean_temp)
            timer.mark("play_called")
            playback_ms = await wait_for_playback_start(voice_client)
            if playback_ms is not None:
                timer.mark("playback_start")
                timer.report(f"mode={playback_mode} ffmpeg_buffer={playback_ms}ms")
            else:
                timer.report("playback_start=timeout")
            if e2e_timer:
                e2e_timer.mark("playback_start")
                e2e_timer.report()
            print("[Voice] Playback started")

        except Exception as play_err:
            self.is_speaking = False
            self.current_voice_channel_id = None
            self._release_turn_lock(voice_channel.id)
            timer.report(f"error={play_err}")
            raise play_err

    async def handle_post_speak_dialogue(self, voice_channel, spoken_text):
        try:
            settings = self.db.get_settings()
            if settings.get("AUTONOMOUS_DIALOGUE") != "true":
                return

            # Wait 2 seconds to make the transition sound natural
            await asyncio.sleep(2)

            # Get the lock
            lock = get_channel_lock(voice_channel.id)

            # Find other companion bots in the same channel
            other_bots = []
            for member in voice_channel.members:
                if member.id == self.client.user.id:
                    continue
                for agent_id, thread in active_threads.items():
                    if thread.client and thread.client.user and thread.client.user.id == member.id:
                        other_bots.append((agent_id, thread))
                        break

            # Combine self and others to get all bots in the channel
            all_bots = [(self.agent_id, self)] + other_bots
            if len(all_bots) <= 1:
                return

            # Sort by name for stable round-robin sequence
            all_bots.sort(key=lambda b: self.db.get_agent(b[0])["name"])

            # Determine target bot based on interjection queue or stable round-robin rotation
            target_agent_id = None
            target_thread = None

            if lock.interrupted_queue:
                target_agent_id = lock.interrupted_queue.pop(0)
                # Find the thread for this agent
                for agent_id, thread in all_bots:
                    if agent_id == target_agent_id:
                        target_thread = thread
                        break
                print(f"[TurnLock] Triggering queued interjection for: {target_agent_id}")
            
            if not target_thread:
                # Stable round-robin rotation
                last_id = lock.last_speaker_id or self.agent_id
                try:
                    last_idx = [b[0] for b in all_bots].index(last_id)
                except ValueError:
                    last_idx = 0
                
                next_idx = (last_idx + 1) % len(all_bots)
                target_agent_id, target_thread = all_bots[next_idx]
                print(f"[TurnLock] Stable round-robin rotation: last={last_id}, next={target_agent_id}")

            # If the next speaker is ourselves, do not trigger a recursive call
            if target_agent_id == self.agent_id:
                return

            # Set lock owner to the target bot
            lock.lock_owner = target_agent_id

            # Trigger response on target bot's loop
            asyncio.run_coroutine_threadsafe(
                target_thread.respond_to_autonomous_dialogue(self.db.get_agent(self.agent_id)["name"], spoken_text, voice_channel),
                target_thread.loop
            )
        except Exception as e:
            print(f"[Harness] Error in post speak dialogue: {e}")
            traceback.print_exc()

    async def respond_to_autonomous_dialogue(self, speaker_name, spoken_text, voice_channel):
        try:
            if not self.client or not self.client.is_ready():
                return

            voice_client = discord.utils.get(self.client.voice_clients, guild=voice_channel.guild)
            if not voice_client or not voice_client.is_connected() or voice_client.channel.id != voice_channel.id:
                return

            db_agent = self.db.get_agent(self.agent_id)
            if not db_agent:
                return

            # Check turn lock
            lock = get_channel_lock(voice_channel.id)
            if lock.lock_owner is not None and lock.lock_owner != self.agent_id:
                if self.agent_id not in lock.interrupted_queue:
                    lock.interrupted_queue.append(self.agent_id)
                    print(f"[TurnLock] respond_to_autonomous_dialogue called for {db_agent['name']} while {lock.lock_owner} is speaking. Queued: {lock.interrupted_queue}")
                return
            
            # Acquire lock
            lock.lock_owner = self.agent_id
            print(f"[TurnLock] Bot {db_agent['name']} acquired lock in autonomous dialogue for channel {voice_channel.id}")

            # Fetch memories for history first
            memories = self.db.get_memories(self.agent_id, limit=12)
            history_text = self.format_conversation_history(memories, db_agent.get("name", "Assistant"))

            # Store the message from the other bot in our memory
            self.db.add_memory(self.agent_id, "user", f"{speaker_name}: {spoken_text}")
            prompt_text = f"[{speaker_name}]: {spoken_text}"

            # Check for session break and episodic consolidation
            last_memories = self.db.get_memories(self.agent_id, limit=1)
            if last_memories:
                last_mem = last_memories[0]
                try:
                    last_time = datetime.strptime(last_mem['createdAt'], "%Y-%m-%d %H:%M:%S")
                    current_time = datetime.utcnow()
                    if (current_time - last_time).total_seconds() > 600:  # 10 minutes
                        last_ep_time = self.db.get_last_episodic_memory_timestamp(self.agent_id)
                        if last_ep_time:
                            mems_to_sum = self.db.get_memories_since(self.agent_id, last_ep_time)
                        else:
                            mems_to_sum = self.db.get_memories(self.agent_id, limit=100)

                        if len(mems_to_sum) >= 4:
                            conv_text = self.format_conversation_history(mems_to_sum, db_agent.get("name", "Assistant"))
                            summary = await self.generate_episodic_summary(db_agent, conv_text)
                            if summary:
                                self.db.add_episodic_memory(self.agent_id, conv_text, summary)
                except Exception as ep_err:
                    print(f"[Memory] Failed to consolidate episodic memory: {ep_err}")

            # Call LLM
            response_text = await self.call_llm_with_tools(
                db_agent, prompt_text, history_text, voice_mode=True
            )
            response_text = re.sub(r'<[^>]+>', '', response_text).strip()

            # Store assistant response in DB
            self.db.add_memory(self.agent_id, "assistant", response_text)

            # Trigger long-term memory consolidation asynchronously
            asyncio.create_task(self.consolidate_long_term_memory_async(db_agent, spoken_text, response_text, user_name=speaker_name))

            # Play voice TTS
            if db_agent.get("voiceProvider") != "none":
                tts_text = self.prepare_text_for_tts(response_text, db_agent.get("voiceProvider"))
                await self.play_voice_tts(
                    db_agent, tts_text, voice_channel, text_prepared=True
                )
        except Exception as err:
            print(f"[Harness] Error responding to autonomous dialogue: {err}")
            traceback.print_exc()
            if voice_channel:
                lock = get_channel_lock(voice_channel.id)
                if lock.lock_owner == self.agent_id:
                    lock.lock_owner = None
                    print(f"[TurnLock] Released lock in autonomous dialogue for channel {voice_channel.id} due to error")

    async def plan_task(self, task):
        import json
        task_id = task["id"]
        title = task["title"]
        description = task["description"]
        
        self.db.add_task_log(task_id, "system", f"Starting task planning for goal: '{title}'")
        
        system_prompt = (
            "You are a master software architect and project manager.\n"
            "Deconstruct the user's goal into a Directed Acyclic Graph (DAG) of logical sub-tasks.\n"
            "Each sub-task must represent a concrete, actionable step that can be executed independently once its parent tasks are completed.\n"
            "You MUST output your response in JSON format as a list of objects. Do NOT include markdown styling or outer formatting. "
            "Output ONLY the JSON array.\n\n"
            "Format:\n"
            "[\n"
            "  {\n"
            "    \"title\": \"Short Title\",\n"
            "    \"description\": \"Detailed description of what to do\",\n"
            "    \"depends_on\": [\"Title of a parent sub-task this task depends on\"]\n"
            "  }\n"
            "]"
        )
        
        prompt = f"Goal to deconstruct:\nTitle: {title}\nDescription: {description}"
        
        try:
            db_agent = self.db.get_agent(self.agent_id)
            plan_json_str = await self.call_llm_raw(db_agent, prompt, system_prompt)
            
            cleaned_json = plan_json_str.strip()
            if cleaned_json.startswith("```json"):
                cleaned_json = cleaned_json[7:]
            if cleaned_json.endswith("```"):
                cleaned_json = cleaned_json[:-3]
            cleaned_json = cleaned_json.strip()
            
            subtasks = json.loads(cleaned_json)
            
            title_to_id = {}
            for sub in subtasks:
                sub_title = sub["title"]
                sub_desc = sub["description"]
                sub_id = self.db.create_task(self.agent_id, sub_title, sub_desc, parent_id=task_id)
                title_to_id[sub_title] = sub_id
                self.db.add_task_log(task_id, "system", f"Created sub-task: '{sub_title}'")
                
            for sub in subtasks:
                sub_title = sub["title"]
                sub_id = title_to_id[sub_title]
                depends_on_list = sub.get("depends_on", [])
                for parent_title in depends_on_list:
                    if parent_title in title_to_id:
                        parent_id = title_to_id[parent_title]
                        self.db.add_task_dependency(sub_id, parent_id)
                        self.db.add_task_log(task_id, "system", f"Linked sub-task '{sub_title}' to depend on '{parent_title}'")
                        
            self.db.update_task_status(task_id, "in_progress")
            self.db.add_task_log(task_id, "system", "Task planning completed. Executing DAG...")
            
        except Exception as e:
            self.db.add_task_log(task_id, "error", f"Planning failed: {e}")
            self.db.update_task_status(task_id, "failed")
            traceback.print_exc()

    async def execute_task(self, sub_task):
        task_id = sub_task["id"]
        title = sub_task["title"]
        description = sub_task["description"]
        
        self.db.update_task_status(task_id, "in_progress")
        self.db.add_task_log(task_id, "system", f"Starting execution of sub-task: '{title}'")
        
        import tools
        
        available_tools = {
            "web_search": tools.web_search,
            "web_fetch": tools.web_fetch,
            "file_read": tools.file_read,
            "file_write": tools.file_write,
            "run_command": tools.run_command
        }
        
        tools_desc = (
            "- web_search(query): Searches the web for information and returns snippets.\n"
            "- web_fetch(url): Fetches raw readable text of a webpage.\n"
            "- file_read(filepath): Reads a file inside the companion workspace.\n"
            "- file_write(filepath, content): Writes a file inside the companion workspace.\n"
            "- run_command(command): Executes a command inside the companion workspace.\n"
        )
        
        system_prompt = (
            f"You are a specialized companion bot agent executing the following sub-task: '{title}'\n"
            f"Description: {description}\n\n"
            "To accomplish this, you must run a step-by-step reasoning and action loop. "
            "At each step, you can think, execute a tool, observe its result, and reason again.\n\n"
            f"Available Tools:\n{tools_desc}\n"
            "You MUST format your output strictly as follows:\n"
            "Thought: Your reasoning about the current state and what to do next.\n"
            "Action: The tool name to invoke (must be one of: web_search, web_fetch, file_read, file_write, run_command) or 'none' if you are ready to complete.\n"
            "Action Input: The exact arguments for the tool (e.g. the search query, the url, or the filepath, etc.). For file_write, provide the raw file content directly here.\n"
            "Final Answer: The final conclusion or output of the task once you are done (only if Action is 'none').\n\n"
            "Example Turn:\n"
            "Thought: I need to check the current layout files.\n"
            "Action: file_read\n"
            "Action Input: templates/index.html\n\n"
            "Begin execution. Respond with 'Thought:', 'Action:', 'Action Input:'."
        )
        
        react_history = []
        max_steps = 15
        
        try:
            db_agent = self.db.get_agent(self.agent_id)
            
            for step in range(max_steps):
                history_text = "\n\n".join(react_history)
                prompt = f"Current Execution History:\n{history_text}\n\nProceed with the next step." if react_history else "Proceed with the first step."
                
                response = await self.call_llm_raw(db_agent, prompt, system_prompt)
                
                thought_match = re.search(r'Thought:(.*?)(?=Action:|Final Answer:|$)', response, re.DOTALL | re.IGNORECASE)
                action_match = re.search(r'Action:(.*?)(?=Action Input:|Final Answer:|$)', response, re.DOTALL | re.IGNORECASE)
                action_input_match = re.search(r'Action Input:(.*?)(?=Final Answer:|$)', response, re.DOTALL | re.IGNORECASE)
                final_answer_match = re.search(r'Final Answer:(.*?)$', response, re.DOTALL | re.IGNORECASE)
                
                thought = thought_match.group(1).strip() if thought_match else ""
                action = action_match.group(1).strip().lower() if action_match else "none"
                action_input = action_input_match.group(1).strip() if action_input_match else ""
                final_answer = final_answer_match.group(1).strip() if final_answer_match else ""
                
                if thought:
                    self.db.add_task_log(task_id, "thought", thought)
                    
                if action != "none" and action in available_tools:
                    self.db.add_task_log(task_id, "tool_call", f"Invoking tool {action} with input:\n{action_input}")
                    
                    tool_func = available_tools[action]
                    if action == "file_write":
                        try:
                            import json
                            data = json.loads(action_input)
                            fpath = data.get("filepath") or data.get("path")
                            fcontent = data.get("content") or ""
                        except:
                            parts = action_input.split("\n", 1)
                            if len(parts) == 2:
                                fpath, fcontent = parts[0].strip(), parts[1]
                            else:
                                fpath, fcontent = action_input.strip(), ""
                        observation = tool_func(fpath, fcontent)
                    else:
                        if asyncio.iscoroutinefunction(tool_func):
                            observation = await tool_func(action_input)
                        else:
                            observation = tool_func(action_input)
                        
                    self.db.add_task_log(task_id, "tool_result", f"Tool output:\n{observation}")
                    
                    react_history.append(
                        f"Thought: {thought}\n"
                        f"Action: {action}\n"
                        f"Action Input: {action_input}\n"
                        f"Observation: {observation}"
                    )
                else:
                    ans = final_answer or thought
                    self.db.add_task_log(task_id, "completion", f"Sub-task completed successfully!\nFinal Answer: {ans}")
                    self.db.update_task_status(task_id, "completed")
                    return
                    
            raise Exception("Sub-task reached max execution steps without completion.")
            
        except Exception as e:
            self.db.add_task_log(task_id, "error", f"Execution failed: {e}")
            self.db.update_task_status(task_id, "failed")
            traceback.print_exc()

    async def task_poller(self):
        print(f"[TaskPoller] Starting task poller for bot: {self.agent_id}")
        while self.running:
            try:
                all_tasks = self.db.get_agent_tasks(self.agent_id)
                
                main_pending = [t for t in all_tasks if t["parentId"] is None and t["status"] == "pending"]
                for main_task in main_pending:
                    await self.plan_task(main_task)
                    
                sub_pending = [t for t in all_tasks if t["parentId"] is not None and t["status"] == "pending"]
                for sub_task in sub_pending:
                    dep_ids = self.db.get_task_dependencies(sub_task["id"])
                    all_completed = True
                    for dep_id in dep_ids:
                        dep_task = self.db.get_task(dep_id)
                        if not dep_task or dep_task["status"] != "completed":
                            all_completed = False
                            break
                    if all_completed:
                        await self.execute_task(sub_task)
                        
                main_active = [t for t in all_tasks if t["parentId"] is None and t["status"] == "in_progress"]
                for main_task in main_active:
                    sub_tasks = self.db.get_sub_tasks(main_task["id"])
                    if sub_tasks:
                        statuses = [s["status"] for s in sub_tasks]
                        if all(st == "completed" for st in statuses):
                            self.db.update_task_status(main_task["id"], "completed")
                            self.db.add_task_log(main_task["id"], "system", "Goal completed successfully!")
                        elif any(st == "failed" for st in statuses):
                            self.db.update_task_status(main_task["id"], "failed")
                            self.db.add_task_log(main_task["id"], "system", "Goal failed due to sub-task failure.")
                            
            except Exception as e:
                print(f"[TaskPoller] Error in task poller: {e}")
                traceback.print_exc()
                
            await asyncio.sleep(5)

    def stop_bot(self):
        if self.loop and self.client:
            # Disconnect all active voice clients first
            for voice_client in list(self.client.voice_clients):
                asyncio.run_coroutine_threadsafe(voice_client.disconnect(), self.loop)
            
            # Log client out
            future = asyncio.run_coroutine_threadsafe(self.client.close(), self.loop)
            try:
                future.result(timeout=10)
            except Exception as e:
                print(f"[Harness] Error stopping client websocket: {e}")
            bot_statuses[self.agent_id] = "offline"

# --- Thread Management Helpers for Flask ---

def start_agent(agent_id, db):
    if agent_id in active_threads and active_threads[agent_id].running:
        stop_agent(agent_id)

    thread = DiscordBotThread(agent_id, db)
    active_threads[agent_id] = thread
    thread.start()

def stop_agent(agent_id):
    if agent_id in active_threads:
        thread = active_threads[agent_id]
        thread.stop_bot()
        thread.join(timeout=5)
        active_threads.pop(agent_id, None)
    bot_statuses[agent_id] = "offline"

def get_bot_status(agent_id):
    return bot_statuses.get(agent_id, "offline")

def get_bot_error(agent_id):
    return bot_errors.get(agent_id, None)

def get_voice_channels_for_bot(agent_id):
    thread = active_threads.get(agent_id)
    if not thread or not thread.client or not thread.client.is_ready():
        return []
    
    channels = []
    for guild in thread.client.guilds:
        for channel in guild.voice_channels:
            # Check permissions
            permissions = channel.permissions_for(guild.me)
            if permissions.connect and permissions.speak:
                channels.append({
                    "id": str(channel.id),
                    "name": channel.name,
                    "guildId": str(guild.id),
                    "guildName": guild.name
                })
    return channels

def get_active_voice_channel_for_bot(agent_id):
    thread = active_threads.get(agent_id)
    if not thread or not thread.client or not thread.client.is_ready():
        return None
    for voice_client in thread.client.voice_clients:
        if voice_client.is_connected():
            return str(voice_client.channel.id)
    return None

async def _join_channel_task(thread, guild_id, channel_id):
    guild = thread.client.get_guild(int(guild_id))
    channel = thread.client.get_channel(int(channel_id))
    if not guild or not channel:
        raise Exception("Guild or Channel not found in cache.")

    voice_client = discord.utils.get(thread.client.voice_clients, guild=guild)
    if voice_client:
        try:
            await voice_client.move_to(channel)
        except Exception:
            try:
                await voice_client.disconnect(force=True)
            except Exception:
                pass
            await channel.connect(self_mute=False, self_deaf=False)
    else:
        try:
            await channel.connect(self_mute=False, self_deaf=False)
        except discord.ClientException:
            for vc in list(thread.client.voice_clients):
                if vc.guild.id == guild.id:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
            await channel.connect(self_mute=False, self_deaf=False)
    thread.manual_guild_connections.add(guild.id)

async def _leave_channel_task(thread, guild_id):
    guild = thread.client.get_guild(int(guild_id))
    if not guild:
        return
    voice_client = discord.utils.get(thread.client.voice_clients, guild=guild)
    if voice_client:
        await voice_client.disconnect()
    thread.manual_guild_connections.discard(guild.id)

def join_voice_channel_for_bot(agent_id, guild_id, channel_id):
    thread = active_threads.get(agent_id)
    if not thread or not thread.client or not thread.client.is_ready():
        raise Exception("Bot is not ready or is offline.")
    
    future = asyncio.run_coroutine_threadsafe(
        _join_channel_task(thread, guild_id, channel_id), thread.loop
    )
    return future.result(timeout=10)

def leave_voice_channel_for_bot(agent_id, guild_id):
    thread = active_threads.get(agent_id)
    if not thread or not thread.client or not thread.client.is_ready():
        raise Exception("Bot is not ready or is offline.")
    
    future = asyncio.run_coroutine_threadsafe(
        _leave_channel_task(thread, guild_id), thread.loop
    )
    return future.result(timeout=10)

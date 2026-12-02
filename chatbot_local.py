import base64
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import time

import requests
import speech_recognition as sr


def _ensure_audio_env():
	"""Ensure PipeWire/PulseAudio env vars and the venv FLAC converter shim are available."""
	_venv_bin = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin")
	if os.path.isdir(_venv_bin) and _venv_bin not in os.environ.get("PATH", ""):
		os.environ["PATH"] = _venv_bin + os.pathsep + os.environ.get("PATH", "")

	uid = os.getuid()
	runtime_dir = os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
	bus_path = f"{runtime_dir}/bus"
	if "DBUS_SESSION_BUS_ADDRESS" not in os.environ and os.path.exists(bus_path):
		os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"


_ensure_audio_env()


@contextlib.contextmanager
def _suppress_alsa_jack_stderr():
	"""Silence C-level ALSA/JACK device-probe spam when PortAudio opens/closes audio devices."""
	try:
		devnull_fd = os.open(os.devnull, os.O_WRONLY)
		saved_stderr_fd = os.dup(2)
		sys.stderr.flush()
		os.dup2(devnull_fd, 2)
		os.close(devnull_fd)
		try:
			yield
		finally:
			os.dup2(saved_stderr_fd, 2)
			os.close(saved_stderr_fd)
	except OSError:
		yield


def _ensure_bluetooth_mic_profile():
	"""If a Bluetooth audio card is connected in A2DP-only mode with no mic source, switch it to HFP/HSP."""
	if not shutil.which("pactl"):
		return
	try:
		sources_out = subprocess.check_output(
			["pactl", "list", "sources", "short"], text=True, stderr=subprocess.DEVNULL
		)
		real_sources = [
			line.split()[1]
			for line in sources_out.splitlines()
			if len(line.split()) >= 2 and not line.split()[1].endswith(".monitor")
		]
		if real_sources:
			return

		cards_out = subprocess.check_output(
			["pactl", "list", "cards", "short"], text=True, stderr=subprocess.DEVNULL
		)
		bt_cards = [
			line.split()[1]
			for line in cards_out.splitlines()
			if len(line.split()) >= 2 and "bluez_card." in line.split()[1]
		]
		for card in bt_cards:
			for profile in (
				"headset-head-unit-msbc",
				"headset-head-unit",
				"headset-head-unit-cvsd",
				"handsfree_head_unit",
			):
				res = subprocess.run(
					["pactl", "set-card-profile", card, profile],
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					check=False,
				)
				if res.returncode == 0:
					time.sleep(1.0)
					break
	except Exception:
		pass


def _select_working_mic_params():
	"""Find a working (device_index, sample_rate) pair for PyAudio/SpeechRecognition."""
	_ensure_bluetooth_mic_profile()
	pyaudio = sr.Microphone.get_pyaudio()

	with _suppress_alsa_jack_stderr():
		pa = pyaudio.PyAudio()
		try:
			candidates = []
			preferred = []
			fallback = []

			for i in range(pa.get_device_count()):
				info = pa.get_device_info_by_index(i)
				if int(info.get("maxInputChannels", 0)) <= 0:
					continue
				name = str(info.get("name", "")).lower()
				default_rate = int(info.get("defaultSampleRate", 16000) or 16000)
				if name in ("pulse", "pipewire", "default"):
					preferred.append((0 if name == "pulse" else 1, i, default_rate, name))
				else:
					fallback.append((i, default_rate, name))

			preferred.sort(key=lambda item: item[0])
			candidates.extend((i, rate, name) for _, i, rate, name in preferred)

			try:
				def_info = pa.get_default_input_device_info()
				def_idx = int(def_info["index"])
				def_rate = int(def_info.get("defaultSampleRate", 16000) or 16000)
				def_name = str(def_info.get("name", ""))
				if all(c[0] != def_idx for c in candidates):
					candidates.insert(0, (def_idx, def_rate, def_name))
			except Exception:
				pass

			for item in fallback:
				if all(c[0] != item[0] for c in candidates):
					candidates.append(item)

			for idx, default_rate, name in candidates:
				rates_to_try = []
				for r in (default_rate, 16000, 48000, 44100, 8000):
					if r > 0 and r not in rates_to_try:
						rates_to_try.append(r)

				for rate in rates_to_try:
					try:
						stream = pa.open(
							format=pyaudio.paInt16,
							channels=1,
							rate=rate,
							input=True,
							input_device_index=idx,
							frames_per_buffer=1024,
						)
						stream.stop_stream()
						stream.close()
						return idx, rate, name
					except Exception:
						continue
		finally:
			pa.terminate()

	return None, None, None


@contextlib.contextmanager
def _quiet_microphone():
	device_index, sample_rate, device_name = _select_working_mic_params()
	if device_index is None or sample_rate is None:
		raise RuntimeError(
			"No working microphone input device was detected.\n"
			"  • If using Bluetooth earphones, connect them first: ./connect_bluetooth_headphone.sh\n"
			"  • If using a USB microphone, check that it appears in: arecord -l"
		)

	print(f"🎤 Using microphone: '{device_name}' (index={device_index}, rate={sample_rate} Hz)")
	with _suppress_alsa_jack_stderr():
		mic = sr.Microphone(device_index=device_index, sample_rate=sample_rate)
		source = mic.__enter__()
	if source.stream is None:
		with _suppress_alsa_jack_stderr():
			mic.__exit__(None, None, None)
		raise RuntimeError(f"Failed to open audio stream on microphone '{device_name}'.")
	try:
		yield source
	finally:
		with _suppress_alsa_jack_stderr():
			mic.__exit__(None, None, None)


# Voice input
recognizer = sr.Recognizer()

# Local Ollama config
# Split local text Q&A model and local vision model for accurate responses.
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat")
OLLAMA_TEXT_MODEL = os.getenv("OLLAMA_TEXT_MODEL", os.getenv("LOCAL_MODEL", "llama3.2:1b"))
OLLAMA_VISION_MODEL = os.getenv("OLLAMA_VISION_MODEL", os.getenv("OLLAMA_MODEL", "moondream:latest"))
TEXT_TIMEOUT_SEC = int(os.getenv("TEXT_TIMEOUT_SEC", "120"))
VISION_TIMEOUT_SEC = int(os.getenv("VISION_TIMEOUT_SEC", "120"))

# Camera config
IMAGE_PATH = "/home/pi/live_snap.jpg"
IMAGE_WIDTH = 320
IMAGE_HEIGHT = 240
IMAGE_ROTATION = int(os.getenv("CAPTURE_ROTATION", "180"))


def speak(text, log_output=True):
	if not text.strip():
		return
	if log_output:
		print(f"🎙️ Assistant: {text}", flush=True)

	# Synthesize speech to a WAV file with flite and play via PipeWire/PulseAudio/ALSA
	# to avoid raw ALSA device conflicts and stderr spam.
	tmp_wav = None
	try:
		with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
			tmp_wav = tf.name

		synth = subprocess.run(
			["flite", "-voice", "slt", "-t", text, "-o", tmp_wav],
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			check=False,
		)
		if synth.returncode == 0 and os.path.exists(tmp_wav) and os.path.getsize(tmp_wav) > 0:
			# Wake Bluetooth sink if needed to prevent clipping the first word
			subprocess.run(
				["espeak-ng", "-a", "0", "wake"],
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				check=False,
			)
			time.sleep(0.3)

			for player in (["paplay", tmp_wav], ["pw-play", tmp_wav], ["aplay", "-q", tmp_wav]):
				if not shutil.which(player[0]):
					continue
				res = subprocess.run(
					player,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					check=False,
				)
				if res.returncode == 0:
					return

		# Fallback to direct flite playback with ALSA warnings suppressed
		subprocess.run(
			["flite", "-voice", "slt", "-t", text],
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			check=False,
		)
	finally:
		if tmp_wav and os.path.exists(tmp_wav):
			try:
				os.remove(tmp_wav)
			except OSError:
				pass


def is_image_query(query):
	image_keywords = [
		"look",
		"see",
		"camera",
		"surroundings",
		"surrounding",
		"front",
		"what is this",
		"what do you see",
		"read this",
		"sign",
		"photo",
		"picture",
		"image",
	]
	query_lower = query.lower()
	return any(keyword in query_lower for keyword in image_keywords)


def capture_image(output_path):
	"""Capture one frame using rpicam-still; fallback to raspi-still if needed."""
	commands = [
		[
			"rpicam-still",
			"-t",
			"400",
			"-o",
			output_path,
			"--width",
			str(IMAGE_WIDTH),
			"--height",
			str(IMAGE_HEIGHT),
			"--rotation",
			str(IMAGE_ROTATION),
			"-n",
		],
		[
			"raspi-still",
			"-t",
			"400",
			"-o",
			output_path,
			"--width",
			str(IMAGE_WIDTH),
			"--height",
			str(IMAGE_HEIGHT),
			"--rotation",
			str(IMAGE_ROTATION),
			"-n",
		],
	]

	for cmd in commands:
		if not shutil.which(cmd[0]):
			continue
		try:
			result = subprocess.run(cmd, capture_output=True, text=True, check=False)
			if result.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
				print(f"📷 Image captured: {output_path} via {cmd[0]}", flush=True)
				return True
			print(f"⚠️ Capture failed with {cmd[0]}: {result.stderr.strip()}", flush=True)
		except OSError as e:
			print(f"⚠️ Camera error with {cmd[0]}: {e}", flush=True)

	return False


def _drain_mic_buffer(source):
	"""Discard any audio frames captured in the microphone buffer while TTS was playing."""
	pa_stream = getattr(getattr(source, "stream", None), "pyaudio_stream", None)
	if pa_stream is None:
		return
	try:
		for _ in range(250):
			avail = pa_stream.get_read_available()
			if avail <= 0:
				break
			pa_stream.read(min(avail, source.CHUNK * 4), exception_on_overflow=False)
	except Exception:
		pass


def ask_local_text(user_query):
	payload = {
		"model": OLLAMA_TEXT_MODEL,
		"messages": [
			{
				"role": "system",
				"content": "You are a helpful voice assistant. Answer accurately in one concise sentence (under 20 words).",
			},
			{"role": "user", "content": user_query},
		],
		"stream": False,
		"options": {
			"num_ctx": 1024,
			"num_predict": 48,
			"temperature": 0.2,
		},
	}

	response = requests.post(OLLAMA_URL, json=payload, timeout=TEXT_TIMEOUT_SEC)
	if response.status_code != 200:
		print(f"⚠️ Text API error {response.status_code}: {response.text}", flush=True)
		return f"Local text model '{OLLAMA_TEXT_MODEL}' returned an error."

	data = response.json()
	text = data.get("message", {}).get("content", "").strip()
	return text or "I did not get a response from the local text model."


def ask_local_vision(user_query):
	if not capture_image(IMAGE_PATH):
		return "I could not capture an image right now."

	with open(IMAGE_PATH, "rb") as f:
		b64_image = base64.b64encode(f.read()).decode("utf-8")

	if "moondream" in OLLAMA_VISION_MODEL.lower():
		messages = [
			{
				"role": "user",
				"content": f"{user_query}\nAnswer in one short sentence based only on this image.",
				"images": [b64_image],
			},
		]
	else:
		messages = [
			{
				"role": "system",
				"content": "Describe only what is visible in the image in one brief sentence.",
			},
			{
				"role": "user",
				"content": user_query,
				"images": [b64_image],
			},
		]

	payload = {
		"model": OLLAMA_VISION_MODEL,
		"messages": messages,
		"stream": False,
		"options": {
			"num_ctx": 2048,
			"num_predict": 64,
			"temperature": 0.2,
		},
	}

	response = requests.post(OLLAMA_URL, json=payload, timeout=VISION_TIMEOUT_SEC)
	if response.status_code != 200:
		print(f"⚠️ Vision API error {response.status_code}: {response.text}", flush=True)
		return f"Local vision model '{OLLAMA_VISION_MODEL}' returned an error."

	data = response.json()
	text = data.get("message", {}).get("content", "").strip()
	return text or "I did not get a response from the local vision model."


def ask_local(user_query, include_image=False):
	start_time = time.time()
	try:
		if include_image:
			answer = ask_local_vision(user_query)
		else:
			answer = ask_local_text(user_query)
		latency = time.time() - start_time
		return answer, latency
	except requests.RequestException as e:
		latency = time.time() - start_time
		print(f"⚠️ Local API exception: {e}")
		if "Read timed out" in str(e):
			return "Local model timed out. Try again, or increase TEXT_TIMEOUT_SEC/VISION_TIMEOUT_SEC.", latency
		return "Local Ollama server is not reachable right now.", latency


def warmup_model():
	"""Warm text model into memory to reduce first user-query timeout risk."""
	payload = {
		"model": OLLAMA_TEXT_MODEL,
		"messages": [{"role": "user", "content": "Reply with one word: ready"}],
		"stream": False,
		"options": {
			"num_ctx": 1024,
			"num_predict": 2,
			"temperature": 0,
		},
	}

	try:
		print(f"🔥 Warming up local text model ({OLLAMA_TEXT_MODEL})...", flush=True)
		requests.post(OLLAMA_URL, json=payload, timeout=TEXT_TIMEOUT_SEC)
		print("✅ Warmup completed.", flush=True)
	except requests.RequestException as e:
		print(f"⚠️ Warmup skipped: {e}", flush=True)


def _listen_for_command(source, total_timeout=10.0):
	"""Wait for a spoken user command after wake-word confirmation."""
	deadline = time.time() + total_timeout
	while True:
		remaining = deadline - time.time()
		if remaining <= 0.5:
			return None
		try:
			command_audio = recognizer.listen(
				source,
				timeout=min(6.0, remaining),
				phrase_time_limit=10,
			)
			command_text = recognizer.recognize_google(command_audio).strip()  # type: ignore[attr-defined]
			if command_text:
				return command_text
		except sr.WaitTimeoutError:
			return None
		except sr.UnknownValueError:
			# Brief noise/breath before speech: keep waiting if time remains in command window
			continue
		except sr.RequestError as e:
			print(f"⚠️ Speech Recognition service error: {e}", flush=True)
			return None


def listen_for_wake_word_and_query():
	try:
		mic_ctx = _quiet_microphone()
		source = mic_ctx.__enter__()
	except RuntimeError as e:
		print(f"\n❌ Audio Error: {e}")
		sys.exit(1)

	wake_words = ["hello pi", "hello pie", "hello bhai", "hello by", "hello bye", "aloe pie"]

	try:
		print("\n🎧 Adjusting for ambient noise...", flush=True)
		recognizer.adjust_for_ambient_noise(source, duration=1)

		while True:
			_drain_mic_buffer(source)
			print("⏳ Listening for 'hello pi'...", flush=True)

			# Stay quietly in wake-word detection mode until a wake word is spoken
			while True:
				try:
					audio = recognizer.listen(source, timeout=5, phrase_time_limit=5)
					text = recognizer.recognize_google(audio).lower().strip()  # type: ignore[attr-defined]
					if any(ww in text for ww in wake_words):
						break
				except sr.WaitTimeoutError:
					continue
				except sr.UnknownValueError:
					continue
				except sr.RequestError as e:
					print(f"⚠️ Speech Recognition service error: {e}", flush=True)
					time.sleep(1)

			# Play "I am listening" first, flush any mic echo, then print "Waiting for command..."
			speak("I am listening.", log_output=False)
			time.sleep(0.2)
			_drain_mic_buffer(source)
			print("🟢 Waiting for command...", flush=True)

			command_text = _listen_for_command(source, total_timeout=10.0)
			if not command_text:
				print("⚠️ No command heard.", flush=True)
				continue

			print(f"🗣️ Command: {command_text}", flush=True)
			include_image = is_image_query(command_text)
			active_model = OLLAMA_VISION_MODEL if include_image else OLLAMA_TEXT_MODEL
			print(f"⏳ Waiting for response from local model ({active_model})...", flush=True)
			answer, latency = ask_local(command_text, include_image=include_image)

			print(f"🤖 Response ({latency:.2f}s): {answer}", flush=True)
			speak(answer, log_output=False)
			time.sleep(0.2)
			_drain_mic_buffer(source)

	except KeyboardInterrupt:
		print("\n🛑 Stopping chatbot...")
	finally:
		mic_ctx.__exit__(None, None, None)


if __name__ == "__main__":
	print("🚀 iVisAssist Local-Only Voice Chatbot ONLINE")
	print(f"📝 Text model:   {OLLAMA_TEXT_MODEL}")
	print(f"🖼️ Vision model: {OLLAMA_VISION_MODEL}")
	print(f"🏠 Endpoint:     {OLLAMA_URL}")
	print(f"⏱️ Text timeout: {TEXT_TIMEOUT_SEC}s, Vision timeout: {VISION_TIMEOUT_SEC}s")
	warmup_model()
	listen_for_wake_word_and_query()

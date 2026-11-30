import tools

stage_res = tools.prepare_autonomous_task("Task A", "print('Original A')")
token = stage_res["confirmation_token"]
print("1. Staged Token:", token)

# Test 17: Try to approve with a TAMPERED hash
print("\n--- TEST 17: TAMPERING CHECK ---")
tools._handle_ui_decision(token, expected_hash="FAKE_HASH_XYZ", approved=True)

# Test 18: Try to approve via voice
print("\n--- TEST 18: VOICE APPROVAL CHECK ---")
voice_res = tools.execute_tool("confirm_action", {"confirmation_token": token})
print("Voice Result:", voice_res.get("ok"), "->", voice_res.get("error"))

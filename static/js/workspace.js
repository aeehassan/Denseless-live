async function createNewChat(topicId, chatName) {
  // 1. Generate the UUIDv4 on the client
  const clientGeneratedId = crypto.randomUUID();

  // 2. Include both the ID and the name in the payload
  const payload = {
    id: clientGeneratedId,
    name: chatName,
  };

  try {
    const response = await fetch(`/api/workspace/${topicId}/conversations`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        // Include your custom JWT auth headers here
        Authorization: `Bearer ${localStorage.getItem("token")}`,
      },
      body: JSON.stringify(payload),
    });

    // The backend will return 201 Created on the first attempt,
    // or 200 OK if this specific request is a network retry.
    if (response.ok) {
      const newChat = await response.json();
      console.log("Chat created successfully:", newChat);
      // Append newChat to your UI sidebar here
      return newChat;
    } else if (response.status === 409) {
      alert("A conversation with this name already exists for this topic.");
    } else {
      console.error("Failed to create chat. Status:", response.status);
    }
  } catch (error) {
    console.error("Network error during chat creation:", error);
    // The beauty of the idempotent backend: if the user clicks "try again"
    // and passes the same clientGeneratedId, the backend won't crash.
  }
}


async function sendChatMessage(topicId, chatId, userMessage, isCondensed = false) {
    // 1. Generate the UUIDv4 for this specific message attempt
    const messageId = crypto.randomUUID();

    // 2. Build the payload matching your SendMessageRequest schema
    const payload = {
        message_id: messageId,
        message: userMessage,
        from_condensed_notes: isCondensed
    };

    // OPTIONAL: Append the user's message to the UI instantly here
    // displayUserMessage(userMessage);
    // showAiTypingIndicator();

    try {
        const response = await fetch(`/api/workspace/${topicId}/conversations/${chatId}/message`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                // Adjust this depending on your auth setup (HttpOnly Cookie vs LocalStorage)
                'Authorization': `Bearer ${localStorage.getItem('token')}` 
            },
            body: JSON.stringify(payload)
        });

        if (response.ok) { // Catches 200 OK (both first-time success and idempotent retries)
            const data = await response.json();
            console.log("AI Response received:", data.answer);
            // hideAiTypingIndicator();
            // displayAiMessage(data.answer);
            return data.answer;
        } 
        else if (response.status === 409) {
            // 🛡️ The Idempotency Guardrail: The AI is still thinking!
            console.warn("Message is still processing.");
            alert("The AI is still generating a response. Please wait a moment.");
        }
        else if (response.status === 402) {
            // Token Gate
            alert("You have no tokens remaining. Please upgrade your plan.");
        }
        else if (response.status === 503) {
            // 🛡️ The Network Fault Tolerance Guardrail
            // If this fires, you could actually write a script to auto-retry 
            // the fetch call passing the EXACT SAME `payload`!
            console.error("Network issue. Safe to retry.");
            alert("Network connection dropped. Click send again to retry.");
        }
        else {
            console.error("Failed to send message. Status:", response.status);
            alert("An error occurred. Please try again.");
        }

    } catch (error) {
        console.error("Critical network error during message send:", error);
        alert("Unable to reach the server. Please check your internet connection.");
    }
}
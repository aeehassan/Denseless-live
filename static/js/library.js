/**
 * <!-- At the bottom of your Jinja2 template, just before </body> -->
    <script src="{{ url_for('static', path='/js/library.js') }}"></script>


    document.getElementById('create-course-form').addEventListener('submit', async (e) => {
    e.preventDefault(); // Stop the default HTML form submission
    
    const courseNameInput = document.getElementById('course-name-input');
    
    // Call the function we just wrote
    await createCourse(courseNameInput.value);
});
 */

async function createCourse(courseName) {
  // 1. Generate the unique ID on the client
  const courseId = crypto.randomUUID();

  try {
    const response = await fetch("http://your-api-url/library/courses", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${localStorage.getItem("access_token")}`,
      },
      body: JSON.stringify({
        id: courseId, // Send the generated ID
        name: courseName, // Send the course name
      }),
    });

    if (response.ok) {
      const data = await response.json();
      console.log("Course created successfully:", data);
      // Update your UI here
    } else {
      console.error("Failed to create course");
    }
  } catch (error) {
    // If this network error triggers, your frontend can safely retry
    // using the exact same `courseId` generated at the top!
    console.error("Network error, safe to retry:", error);
  }
}

/**
 * in your Jinja2 template for uploading the PDF, you will capture the file input like this
 * 
 * document.getElementById('create-topic-form').addEventListener('submit', async (e) => {
    e.preventDefault(); 
    
    // Grab the values from your HTML elements
    const courseId = document.getElementById('current-course-id').value;
    const titleInput = document.getElementById('topic-title-input').value;
    
    // Grab the actual file object from the file input
    const fileInput = document.getElementById('pdf-upload-input');
    const pdfFile = fileInput.files[0]; 

    if (!pdfFile) {
        alert("Please select a PDF file.");
        return;
    }

    // Execute the atomic creation
    await createTopic(courseId, titleInput, pdfFile);
});
 */
async function createTopic(courseId, topicTitle, fileObject) {
    // 1. Generate the idempotent ID on the client
    const topicId = crypto.randomUUID();

    // 2. Build the multipart/form-data payload
    const formData = new FormData();
    formData.append('topic_id', topicId);
    formData.append('title', topicTitle);
    formData.append('file', fileObject); // This is the file from your <input type="file">

    try {
        const response = await fetch(`http://your-api-url/library/courses/${courseId}/topics`, {
            method: 'POST',
            headers: {
                // IMPORTANT: Do NOT set 'Content-Type' manually when sending FormData.
                // The browser will automatically set it to 'multipart/form-data' 
                // and append the necessary boundary markers.
                'Authorization': `Bearer ${localStorage.getItem('access_token')}`
            },
            body: formData
        });

        if (response.ok) {
            const data = await response.json();
            console.log("Topic created successfully:", data);
            // Update your UI (e.g., add the new topic to the list)
        } else {
            const errorData = await response.json();
            console.error("Failed to create topic:", errorData.detail);
        }
    } catch (error) {
        // If the network drops here, the frontend can safely retry this exact function 
        // with the same topicId, and your backend will seamlessly pick up the slack!
        console.error("Network error during topic creation. Safe to retry.", error);
    }
}

async function generateCondensedNotes(courseId, topicId) {
    const generateBtn = document.getElementById('generate-notes-btn');
    
    // 1. Immediately disable the button and update the UI to indicate work is happening
    generateBtn.disabled = true;
    generateBtn.innerText = "Generating... (This may take a minute)";
    generateBtn.classList.add("loading-state"); // Optional: Add CSS for a loading spinner

    try {
        const response = await fetch(`http://your-api-url/library/courses/${courseId}/topics/${topicId}/generate-notes`, {
            method: 'POST',
            headers: {
                'Authorization': `Bearer ${localStorage.getItem('access_token')}`
            }
        });

        const data = await response.json();

        if (response.ok) {
            console.log("Success:", data.message);
            generateBtn.innerText = "Notes Generated!";
            // Do NOT re-enable the button here. The task is done. 
            // Trigger a UI refresh to show the new notes instead.
        } else {
            console.error("Failed:", data.detail);
            // 2. ONLY re-enable the button if the request explicitly failed
            generateBtn.disabled = false;
            generateBtn.innerText = "Generate Notes";
        }
    } catch (error) {
        console.error("Network error:", error);
        // 2. Re-enable the button on network drop so the user can safely trigger our idempotent retry
        generateBtn.disabled = false;
        generateBtn.innerText = "Generate Notes";
    }
}
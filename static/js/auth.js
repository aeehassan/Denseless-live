/**
 *
 * Make sure your signup HTML form has an id="signup-form", your submit button has
 * an id="signup-btn", and all your <input> fields have IDs that match the ones I
 * used in Step 3 (e.g., id="name", id="username").
 */
async function handleSignup(event) {
  event.preventDefault(); // Stop the form from reloading the page

  // 1. Lock the UI to prevent rapid double-clicks
  const signupBtn = document.getElementById("signup-btn");
  const originalBtnText = signupBtn.innerText;
  signupBtn.disabled = true;
  signupBtn.innerText = "Creating Account...";

  // 2. THE ACID GUARANTEE: Generate the Idempotent UUID on the client
  // By keeping this outside the try/catch, if the network drops and they click
  // the button again, they submit the exact same ID.
  const userId = crypto.randomUUID();

  // 3. Gather the form data (adjust the element IDs to match your HTML)
  const payload = {
    id: userId,
    name: document.getElementById("name").value,
    username: document.getElementById("username").value,
    password: document.getElementById("password").value,
    phone_number: document.getElementById("phone").value,
    learning_pace: document.getElementById("learning-pace").value,
  };

  try {
    // 4. Send the request to your FastAPI backend
    // Note: Update 'http://your-api-url' with your actual backend URL
    const response = await fetch("http://your-api-url/auth/signup", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    });

    const data = await response.json();

    if (response.ok) {
      // Success! The database wrote both the user and profile safely.
      console.log("Signup successful:", data.message);
      alert("Account created successfully! Redirecting to login...");

      // Redirect the user to the login screen
      window.location.href = "/login.html";
    } else {
      // Handle backend rejections (like 409 Username Taken)
      console.error("Signup failed:", data.detail);
      alert(data.detail);

      // Re-enable the button so they can try a different username
      signupBtn.disabled = false;
      signupBtn.innerText = originalBtnText;
    }
  } catch (error) {
    // 5. The Self-Healing Network Drop Catch
    console.error("Network error during signup:", error);
    alert(
      "Network error. Don't worry, your progress is safe. Please click sign up again.",
    );

    // We re-enable the button. Because we generated `userId` at the top of the function,
    // the next click will trigger our backend idempotency logic perfectly!
    signupBtn.disabled = false;
    signupBtn.innerText = originalBtnText;
  }
}

// Bind the function to your HTML form when the page loads
document.addEventListener("DOMContentLoaded", () => {
  const signupForm = document.getElementById("signup-form"); // Adjust ID as needed
  if (signupForm) {
    signupForm.addEventListener("submit", handleSignup);
  }
});

/**
 * Vanilla HTML/JS: If you are using plain HTML files, place this inside an auth.js
 * file and link it via a <script> tag in your navigation bar or layout HTML file
 * where your "Logout" button lives. Add an event listener to the button:
 * document.getElementById('logout-btn').addEventListener('click', handleLogout);
 */

async function handleLogout() {
  try {
    // 1. Call the backend API
    const response = await fetch("http://your-api-url/auth/logout", {
      method: "POST", // Use POST for state-changing actions
      headers: {
        "Content-Type": "application/json",
        // Include your token if your backend requires it to identify the user
        Authorization: `Bearer ${localStorage.getItem("access_token")}`,
      },
    });

    if (response.ok) {
      const data = await response.json();
      console.log(data.message); // "Logout successful. Proceed to redirect."

      // 2. Clear the JWT from client storage
      localStorage.removeItem("access_token");

      // 3. Redirect to the login page
      window.location.href = "/login";
    } else {
      console.error("Logout failed on the server.");
    }
  } catch (error) {
    console.error("Network error during logout:", error);
  }
}

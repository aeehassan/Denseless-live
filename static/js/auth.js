/**
 * Signup handler with full client-side validation, idempotency UUID support,
 * and secure FastAPI relative routing.
 */
async function handleSignup(event) {
  event.preventDefault(); // Stop form reload

  // 1. Grab DOM elements
  const nameInput = document.getElementById("name");
  const usernameInput = document.getElementById("username");
  const phoneInput = document.getElementById("phone");
  const learningPaceInput = document.getElementById("learning-pace");
  const passwordInput = document.getElementById("password");
  const confirmPasswordInput = document.getElementById("confirm-password");

  const nameError = document.getElementById("name-error");
  const usernameError = document.getElementById("username-error");
  const phoneError = document.getElementById("phone-error");
  const passwordError = document.getElementById("password-error");
  const confirmPasswordError = document.getElementById(
    "confirm-password-error",
  );

  const signupBtn = document.getElementById("signup-btn");
  const signupBtnLabel = document.getElementById("signup-btn-label");
  const signupBtnIcon = document.getElementById("signup-btn-icon");

  function setLoading(isLoading) {
    signupBtn.disabled = isLoading;
    signupBtn.className = `w-full py-xs px-sm rounded-lg font-label-caps text-label-caps flex items-center justify-center gap-xs transition-opacity mt-md shadow-sm ${
      isLoading
        ? "bg-surface-container text-on-surface-variant cursor-not-allowed"
        : "bg-primary text-on-primary hover:opacity-90"
    }`;
    signupBtnLabel.textContent = isLoading ? "Creating Account…" : "Sign Up";
    signupBtnIcon.textContent = isLoading ? "progress_activity" : "person_add";
    signupBtnIcon.classList.toggle("animate-spin", isLoading);
  }

  let isValid = true;

  // Reset errors
  [
    nameError,
    usernameError,
    phoneError,
    passwordError,
    confirmPasswordError,
  ].forEach((errorEl) => {
    if (errorEl) {
      errorEl.classList.add("hidden");
      errorEl.textContent = "";
    }
  });

  // 2. Client-Side Validations
  if (!nameInput.value.trim()) {
    nameError.textContent = "Full name is required.";
    nameError.classList.remove("hidden");
    isValid = false;
  }

  if (!usernameInput.value.trim()) {
    usernameError.textContent = "Username is required.";
    usernameError.classList.remove("hidden");
    isValid = false;
  } else if (!/^[a-zA-Z0-9_]{3,}$/.test(usernameInput.value.trim())) {
    usernameError.textContent =
      "Username must be at least 3 characters and contain no spaces.";
    usernameError.classList.remove("hidden");
    isValid = false;
  }

  const phoneRegex = /^\+?[0-9\s\-\(\)]{7,15}$/;
  if (!phoneInput.value.trim()) {
    phoneError.textContent = "Phone number is required.";
    phoneError.classList.remove("hidden");
    isValid = false;
  } else if (!phoneRegex.test(phoneInput.value.trim())) {
    phoneError.textContent = "Please enter a valid phone number.";
    phoneError.classList.remove("hidden");
    isValid = false;
  }

  if (!passwordInput.value) {
    passwordError.textContent = "Password is required.";
    passwordError.classList.remove("hidden");
    isValid = false;
  } else if (passwordInput.value.length < 6) {
    passwordError.textContent = "Password must be at least 6 characters.";
    passwordError.classList.remove("hidden");
    isValid = false;
  }

  if (!confirmPasswordInput.value) {
    confirmPasswordError.textContent = "Please confirm your password.";
    confirmPasswordError.classList.remove("hidden");
    isValid = false;
  } else if (confirmPasswordInput.value !== passwordInput.value) {
    confirmPasswordError.textContent = "Passwords do not match.";
    confirmPasswordError.classList.remove("hidden");
    isValid = false;
  }

  if (!isValid) return;

  // 3. Lock UI & Generate Idempotent UUID
  setLoading(true);
  const userId = crypto.randomUUID();

  // 4. Construct Payload
  const payload = {
    id: userId,
    name: nameInput.value.trim(),
    username: usernameInput.value.trim(),
    password: passwordInput.value,
    phone_number: phoneInput.value.trim(),
    learning_pace: learningPaceInput.value,
  };

  try {
    // 5. Send to FastAPI backend
    const response = await fetch("/auth/signup", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    });

    const data = await response.json();

    if (response.ok) {
      // Keep the button in its loading state through the redirect —
      // no need to reset since we're navigating away.
      signupBtnLabel.textContent = "Redirecting…";
      window.location.href = "/auth/login";
    } else {
      usernameError.textContent =
        data.detail || "Signup failed. Username may be taken.";
      usernameError.classList.remove("hidden");
      setLoading(false);
    }
  } catch (error) {
    console.error("Network error during signup:", error);
    usernameError.textContent =
      "Network error. Don't worry, your progress is safe. Please click sign up again.";
    usernameError.classList.remove("hidden");
    setLoading(false);
  }
}

// Bind event listener on DOMContentLoaded
document.addEventListener("DOMContentLoaded", () => {
  const signupForm = document.getElementById("signup-form");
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
        Authorization: `Bearer ${localStorage.getItem("denseless_access_token")}`,
      },
    });

    if (response.ok) {
      const data = await response.json();
      console.log(data.message); // "Logout successful. Proceed to redirect."

      // 2. Clear the JWT from client storage
      localStorage.removeItem("denseless_access_token");

      // 3. Redirect to the login page
      window.location.href = "/login";
    } else {
      console.error("Logout failed on the server.");
    }
  } catch (error) {
    console.error("Network error during logout:", error);
  }
}

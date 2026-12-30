
import cv2
import os
import time

# Student name
student_name = input("Enter student name: ").strip()

if not student_name:
    print("Error: Student name cannot be empty.")
    raise SystemExit

# Student dataset folder
folder = os.path.join("dataset", student_name)
os.makedirs(folder, exist_ok=True)

# Face detection model
cascade_path = (
    cv2.data.haarcascades +
    "haarcascade_frontalface_default.xml"
)
face_cascade = cv2.CascadeClassifier(cascade_path)

if face_cascade.empty():
    print("Error: Failed to load the face detection model.")
    raise SystemExit

# Count existing images so old photos are not overwritten
count = len([
    f for f in os.listdir(folder)
    if f.lower().endswith((".jpg", ".jpeg", ".png"))
])

target_count = 150
last_capture = 0

# Open camera
camera = cv2.VideoCapture(0)

if not camera.isOpened():
    print("Error: Unable to open the camera.")
    raise SystemExit

print("\nFace collection started!")
print("Look straight, then turn slightly left and right, and look slightly up and down.")
print("Make sure your face is clearly visible in each image.")
print("Press Q to stop collecting photos.\n")

try:
    while count < target_count:
        ret, frame = camera.read()

        if not ret:
            print("Error: Unable to read a frame from the camera.")
            break

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        faces = face_cascade.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=5,
            minSize=(80, 80)
        )

        for (x, y, w, h) in faces:
            cv2.rectangle(
                frame,
                (x, y),
                (x + w, y + h),
                (0, 255, 0),
                2
            )

            cv2.putText(
                frame,
                f"New photos: {count}/{target_count}",
                (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (0, 255, 0),
                2
            )

            # Save one photo every 0.5 seconds
            if time.time() - last_capture >= 0.5:
                face = gray[y:y + h, x:x + w]
                face = cv2.resize(face, (200, 200))

                filename = os.path.join(
                    folder, f"face_{count + 1}.jpg"
                )

                saved = cv2.imwrite(filename, face)

                if saved:
                    count += 1
                    last_capture = time.time()
                    print(f"Photo saved: {count}")

                if count >= target_count:
                    break

        cv2.imshow("FaceTrack - Collect Faces", frame)

        if cv2.waitKey(1) & 0xFF == ord("q"):
            print("Photo collection stopped by the user.")
            break

finally:
    camera.release()
    cv2.destroyAllWindows()

print(f"\nTotal photos available: {count}")
print(f"Dataset folder: {folder}")
print("Face collection completed.")

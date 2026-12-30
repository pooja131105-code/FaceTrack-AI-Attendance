
import cv2

camera = cv2.VideoCapture(0, cv2.CAP_DSHOW)

if not camera.isOpened():
    print("Camera could not be opened.")
    raise SystemExit

camera.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
camera.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

cv2.namedWindow("FaceTrack - Camera Test", cv2.WINDOW_NORMAL)
cv2.resizeWindow("FaceTrack - Camera Test", 800, 600)

print("Camera test started. Press Q to exit.")

try:
    while True:
        ret, frame = camera.read()

        if not ret:
            print("Failed to read camera.")
            break

        cv2.imshow("FaceTrack - Camera Test", frame)

        if cv2.waitKey(1) & 0xFF == ord("q"):
            break

finally:
    camera.release()
    cv2.destroyAllWindows()

print("Camera test stopped.")

# app/stream_manager.py
import asyncio
import logging
import time
from subprocess import Popen, PIPE

# Note: We don't call basicConfig here as it's already set in main.py
logger = logging.getLogger(__name__)

class StreamManager:
    def __init__(self):
        self.processes = {}
        self.retry_counts = {}
        self.last_restart = {}
        self.failed_pipelines = {}

    def create_gst_command(self, camera, use_fallback=False):
        try:
            # Log that command creation is starting
            logger.info(f"Creating GStreamer command for camera: {camera.name} (fallback={use_fallback})")
            
            # Construct the RTSP URL
            if camera.username and camera.password:
                rtsp_url = f"rtsp://{camera.username}:{camera.password}@{camera.stream_url}"
            else:
                rtsp_url = f"rtsp://{camera.stream_url}"
            
            # Log the constructed RTSP URL
            logger.info(f"RTSP URL for {camera.name}: {rtsp_url}")
            
            if use_fallback:
                # Fallback pipeline - still try passthrough first, then encode if needed
                command = f'gst-launch-1.0 -v rtspsrc location="{rtsp_url}" do-rtsp-keep-alive=true protocols=tcp retry=10 latency=200 timeout=60000000 ! decodebin ! videoconvert ! x264enc tune=zerolatency bitrate=1500 speed-preset=ultrafast ! flvmux ! rtmpsink sync=false location="rtmp://127.0.0.1:1935/live/{camera.name}"'
                logger.info(f"Using fallback pipeline for {camera.name}")
            else:
                # Primary pipeline - H264 passthrough without re-encoding
                command = f'gst-launch-1.0 -v rtspsrc location="{rtsp_url}" do-rtsp-keep-alive=true protocols=tcp retry=10 latency=100 timeout=50000000 ! rtph264depay ! h264parse ! flvmux ! rtmpsink sync=false location="rtmp://127.0.0.1:1935/live/{camera.name}"'
            
            # Log the generated command
            logger.info(f"Generated GStreamer command for {camera.name}: {command}")
            return command
        except Exception as e:
            # Log any exceptions that occur during command creation
            logger.error(f"Error creating GStreamer command for camera {camera.name}: {str(e)}", exc_info=True)
            raise

    async def start_stream(self, camera, force_restart=False):
        logger.info(f"Start stream called for camera: {camera.name}")
        
        if camera.name in self.processes and not force_restart:
            logger.warning(f"Stream {camera.name} is already running")
            return

        # Implement exponential backoff for failed cameras
        current_time = time.time()
        if camera.name in self.last_restart:
            time_since_restart = current_time - self.last_restart[camera.name]
            retry_count = self.retry_counts.get(camera.name, 0)
            backoff_time = min(60, 2 ** retry_count)  # Max 60 seconds
            
            if time_since_restart < backoff_time and not force_restart:
                logger.info(f"Camera {camera.name} in backoff period ({backoff_time}s), skipping restart")
                return

        try:
            logger.info(f"Generating command for camera: {camera.name}")
            
            # Try fallback pipeline if primary failed before
            use_fallback = camera.name in self.failed_pipelines
            command = self.create_gst_command(camera, use_fallback)
            logger.info(f"Command generated for {camera.name}: {command}")
            
            process = Popen(
                command,
                stdout=PIPE,
                stderr=PIPE,
                shell=True,
                text=True,
                bufsize=1
            )
            self.processes[camera.name] = process
            self.last_restart[camera.name] = current_time
            
            logger.info(f"Process started for camera: {camera.name}")
            asyncio.create_task(self._monitor_process(camera.name, process, camera))
        except Exception as e:
            logger.error(f"Failed to start stream for camera {camera.name}: {e}", exc_info=True)
            if camera.name in self.processes:
                del self.processes[camera.name]
            self._increment_retry_count(camera.name)



    async def _monitor_process(self, camera_name, process, camera):
        """Enhanced process monitoring with health checks and automatic recovery."""
        logger.info(f"Monitoring process for camera: {camera_name}")
        decode_error_count = 0
        last_output_time = time.time()

        try:
            while True:
                line = process.stdout.readline()
                if line:
                    current_time = time.time()
                    last_output_time = current_time
                    
                    # Count decode errors to trigger fallback
                    if "Could not decode stream" in line:
                        decode_error_count += 1
                        logger.warning(f"{camera_name}: Decode error #{decode_error_count}: {line.strip()}")
                        
                        # After 10 decode errors, mark for fallback pipeline
                        if decode_error_count >= 10 and camera_name not in self.failed_pipelines:
                            logger.error(f"{camera_name}: Too many decode errors, marking for fallback pipeline")
                            self.failed_pipelines[camera_name] = True
                            process.terminate()
                            break
                    elif "ERROR" in line or "WARNING" in line:
                        logger.warning(f"{camera_name}: {line.strip()}")
                
                # Check for hung process (no output for 30 seconds)
                if time.time() - last_output_time > 30:
                    logger.warning(f"{camera_name}: Process appears hung, restarting")
                    process.terminate()
                    break

                # Exit the loop if the process has ended
                if process.poll() is not None:
                    break

                await asyncio.sleep(0.1)
        except Exception as e:
            logger.error(f"Error monitoring camera {camera_name}: {e}", exc_info=True)
        finally:
            return_code = process.poll()
            logger.info(f"Process for {camera_name} exited with code {return_code}")
            if camera_name in self.processes:
                del self.processes[camera_name]
            
            # Schedule restart if process failed
            if return_code != 0:
                self._increment_retry_count(camera_name)
                logger.info(f"Scheduling restart for {camera_name} (retry #{self.retry_counts.get(camera_name, 0)})")
                asyncio.create_task(self._schedule_restart(camera_name, camera))

    def _increment_retry_count(self, camera_name):
        """Increment retry count for failed camera."""
        self.retry_counts[camera_name] = self.retry_counts.get(camera_name, 0) + 1
        if self.retry_counts[camera_name] > 10:
            logger.error(f"Camera {camera_name} has failed {self.retry_counts[camera_name]} times")
    
    async def _schedule_restart(self, camera_name, camera):
        """Schedule automatic restart with exponential backoff."""
        retry_count = self.retry_counts.get(camera_name, 0)
        backoff_time = min(60, 2 ** retry_count)  # Max 60 seconds
        
        logger.info(f"Scheduling restart for {camera_name} in {backoff_time} seconds")
        await asyncio.sleep(backoff_time)
        
        # Only restart if not already running
        if camera_name not in self.processes:
            logger.info(f"Auto-restarting camera {camera_name}")
            await self.start_stream(camera, force_restart=True)
    def check_streams(self):
        """Check the status of all streams with enhanced information."""
        status = {}
        for name, process in self.processes.items():
            if process.poll() is None:
                retry_count = self.retry_counts.get(name, 0)
                fallback = " (fallback)" if name in self.failed_pipelines else ""
                status[name] = f"running{fallback} (retries: {retry_count})"
            else:
                status[name] = f"stopped (exit code: {process.returncode})"
        return status

    async def stop_stream(self, camera_name):
        if camera_name in self.processes:
            process = self.processes[camera_name]
            logger.info(f"Stopping stream: {camera_name}")
            process.terminate()
            await asyncio.sleep(1)
            if process.poll() is None:
                logger.warning(f"Stream {camera_name} did not terminate gracefully, forcing kill")
                process.kill()
            stdout, stderr = process.communicate()
            logger.info(f"Stream {camera_name} stopped. Exit code: {process.returncode}")
            if stderr:
                logger.info(f"Final output: {stderr}")
            del self.processes[camera_name]
            # Reset retry count on successful termination
            if camera_name in self.retry_counts:
                self.retry_counts[camera_name] = 0

    async def stop_all_streams(self):
        logger.info("Stopping all streams...")
        for camera_name in list(self.processes.keys()):
            await self.stop_stream(camera_name)
        logger.info("All streams stopped")
    
    def reset_camera_state(self, camera_name):
        """Reset retry counts and failed state for a camera."""
        if camera_name in self.retry_counts:
            del self.retry_counts[camera_name]
        if camera_name in self.failed_pipelines:
            del self.failed_pipelines[camera_name]
        if camera_name in self.last_restart:
            del self.last_restart[camera_name]
        logger.info(f"Reset state for camera {camera_name}")
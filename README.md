# Smart Parking Assistant System (SPAS)

**Baku, Azerbaijan · Nizami Street Pilot**

Smart Parking Assistant System with Arduino Uno R3 and ultrasonic sensor for real-time parking spot monitoring.

## Features

- 🚗 Real-time parking spot detection
- 📱 Mobile-friendly dashboard
- 📊 Historical data tracking
- 🌡️ CO₂ savings calculation
- 🔄 Automatic Arduino detection
- 📡 Remote access support

## Hardware Requirements

- Arduino Uno R3
- HC-SR04 Ultrasonic Sensor
- LED (for visual indication)
- USB connection

## Software Requirements

- Python 3.8+
- Flask
- Flask-CORS
- PySerial

## Quick Start

1. **Install Dependencies**
   ```bash
   pip install -r requirements.txt
   ```

2. **Connect Arduino**
   - Upload `arduino_radar.ino` to Arduino Uno R3
   - Connect via USB

3. **Run Server**
   ```bash
   python backend.py
   ```

4. **Access Dashboard**
   - Desktop: http://localhost:5000/spas
   - Mobile: http://localhost:5000/mobile

## API Endpoints

- `GET /api/sensor` - Latest sensor reading
- `GET /api/history` - Last 20 readings
- `GET /api/stats` - Aggregated statistics

## Arduino Connection

The system automatically detects Arduino ports:
- Priority: Arduino VID → CH340 → FTDI → ttyACM* → ttyUSB*

## Demo Mode

If no Arduino is connected, the system automatically switches to simulation mode with realistic data.

## Configuration

- **Threshold**: 40cm (distance below = occupied)
- **Baud Rate**: 9600
- **Update Interval**: 500ms

## Project Structure

```
Smart-Parking/
├── backend.py              # Flask server
├── arduino_radar.ino       # Arduino sketch
├── requirements.txt        # Python dependencies
├── README.md              # This file
└── frontend/              # Dashboard files
```

## License

© 2026 Smart Parking Assistant System - Baku Pilot

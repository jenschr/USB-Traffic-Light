/*
  TrafficLight firmware – CH552P, ch55xduino (compiled as C by SDCC, not C++).

  Board settings: CH552 Board, Clock "24 MHz (internal), 5V",
                  USB Settings "USER CODE w/ 148B USB ram" (the sketch brings its own USB serial code in
                  src/usbCdc, so the device can call itself "TrafficLight").

  Commands arrive over USB serial (any baud rate except 1200), one per <...>.
  Upper/lower case and spaces are ignored.
      <red, solid>   <yellow, blink>   <green, slowpulse>   <red, pulse>
      <all, on>      <all, off>        <red>                (no mode = solid)
      <bright, 255, 255, 128>   sets the maximum brightness of red, yellow and green (0-255),
                                saved in the chip's data flash so it survives unplugging
                                and turns all three on, so they can be compared
      <bright>       answers "bright <red> <yellow> <green>"
      <id>           answers "TrafficLight <version>"
      <boot>         jumps to the USB bootloader, ready for flashing
  Every colour command first turns all LEDs off. The answer is "ok" or "err ...".

  Flashing: the arduino-cli upload opens the port at 1200 baud, which also jumps to the
  bootloader. A blank chip or broken firmware: bridge JP1 (bottom side) while plugging in.

  LED wiring: anodes on VBUS, so every LED is on when its pin is LOW.
      P3.0  red     hardware PWM1 (on its alternate pin)
      P3.1  yellow  hardware PWM2 (on its alternate pin)
      P1.6  green   software PWM on Timer2 (the CH552 has only two PWM channels)
*/

#ifndef USER_USB_RAM
#error "Select Tools > USB Settings > USER CODE w/ 148B USB ram"
#endif

#include "src/usbCdc/USBCDC.h"

#define firmwareVersion "1.3"

// ch55xduino pin numbers: port * 10 + bit, so P3.0 = 30
#define redLedPin 30
#define yellowLedPin 31
#define greenLedPin 16

// LED colours as bit flags, so a set of colours fits in one byte
enum {
  noColors = 0,
  redColor = 1,
  yellowColor = 2,
  greenColor = 4,
  allColors = redColor | yellowColor | greenColor
};

enum { offMode, solidMode, blinkMode, pulseMode, slowPulseMode };

#define blinkHalfPeriodMilliseconds 500
#define pulsePeriodMilliseconds 1200
#define slowPulsePeriodMilliseconds 3000

#define fullBrightness 255

// Maximum brightness per colour, so the three can be matched by eye (green is the brightest
// LED). Stored in the CH552's 128-byte data flash: a marker byte, then red, yellow, green.
#define settingsMarkerAddress 0
#define settingsMarkerValue 0x5a // anything else: the flash was never written, use the defaults
#define redMaximumBrightnessAddress 1
#define yellowMaximumBrightnessAddress 2
#define greenMaximumBrightnessAddress 3
#define defaultRedMaximumBrightness 255
#define defaultYellowMaximumBrightness 255
#define defaultGreenMaximumBrightness 60 // matched by eye on the first board (2026-12-07)

__xdata uint8_t redMaximumBrightness = defaultRedMaximumBrightness;
__xdata uint8_t yellowMaximumBrightness = defaultYellowMaximumBrightness;
__xdata uint8_t greenMaximumBrightness = defaultGreenMaximumBrightness;

// From ch55xduino's core (eeprom.c); not declared in Arduino.h
void eeprom_write_byte(__data uint8_t address, __xdata uint8_t value);
uint8_t eeprom_read_byte(__data uint8_t address);

// Green software PWM. Timer2 counts at Fsys / 12 = 2 MHz, so 2040 ticks make one period of
// 980 Hz, the same rate as the hardware PWM. One brightness step = 8 ticks = 4 µs.
#define greenPwmPeriodTicks 2040
#define greenPwmTicksPerBrightnessStep 8
#define greenPwmShortestSegmentTicks 40 // 20 µs: anything shorter and the interrupt can't keep up

// What the host asked for
__xdata uint8_t activeColors = noColors;
__xdata uint8_t activeMode = offMode;
__xdata uint32_t modeStartMilliseconds = 0;

// What the LEDs show right now. ledsNeedRedraw forces an update even when colours and brightness
// are unchanged (new maximum brightness settings, first pass). A separate flag, because every
// brightness value 0-255 is a real value: a "nothing shown" marker of 0xff equals full brightness.
__xdata uint8_t shownColors = noColors;
__xdata uint8_t shownBrightness = 0;
__xdata uint8_t ledsNeedRedraw = 1;

// The command being received, between '<' and '>'
#define commandBufferSize 32
#define maximumCommandWords 4 // "bright, red, yellow, green"
__xdata char commandBuffer[commandBufferSize];
__xdata uint8_t commandLength = 0;
__xdata uint8_t isReceivingCommand = 0;

// Shared between setGreenBrightness() and the Timer2 interrupt.
// Timer2 counts up from its reload value and interrupts when it overflows at 65536,
// so a segment of N ticks needs the reload value 65536 - N.
volatile __data uint16_t greenOnSegmentReloadValue;
volatile __data uint16_t greenOffSegmentReloadValue;
volatile __data uint8_t greenIsInOnSegment;

// Timer2 interrupt: one interrupt per edge, two per PWM period.
// At each overflow the timer loads its next count from RCAP2, so the segment that starts now
// already got its length one interrupt ago. RCAP2 therefore always gets the length of the
// segment *after* the one that starts now.
void Timer2Interrupt(void) __interrupt {
  if (TF2) {
    TF2 = 0;
    if (greenIsInOnSegment) {
      // the off segment starts; the one after it is an on segment
      P1_6 = 1;
      greenIsInOnSegment = 0;
      RCAP2L = greenOnSegmentReloadValue & 0xff;
      RCAP2H = greenOnSegmentReloadValue >> 8;
    } else {
      // the on segment starts; the one after it is an off segment
      P1_6 = 0;
      greenIsInOnSegment = 1;
      RCAP2L = greenOffSegmentReloadValue & 0xff;
      RCAP2H = greenOffSegmentReloadValue >> 8;
    }
  }
}

void stopGreenPwm(void) {
  ET2 = 0;
  TR2 = 0;
  TF2 = 0;
}

void setGreenBrightness(uint8_t brightness) {
  // Fully off and fully on need no PWM: just hold the pin.
  if (brightness == 0) {
    stopGreenPwm();
    P1_6 = 1; // high = off
    return;
  }
  if (brightness == fullBrightness) {
    stopGreenPwm();
    P1_6 = 0; // low = on
    return;
  }

  uint16_t onSegmentTicks = (uint16_t)brightness * greenPwmTicksPerBrightnessStep;
  uint16_t offSegmentTicks = greenPwmPeriodTicks - onSegmentTicks;
  if (onSegmentTicks < greenPwmShortestSegmentTicks) {
    onSegmentTicks = greenPwmShortestSegmentTicks;
  }
  if (offSegmentTicks < greenPwmShortestSegmentTicks) {
    offSegmentTicks = greenPwmShortestSegmentTicks;
  }

  ET2 = 0; // keep the interrupt from reading half-updated values
  greenOnSegmentReloadValue = 0 - onSegmentTicks; // = 65536 - ticks in 16 bits
  greenOffSegmentReloadValue = 0 - offSegmentTicks;

  uint8_t timerIsRunning = TR2;
  if (!timerIsRunning) {
    // Start with an off segment now, and queue an on segment after it.
    greenIsInOnSegment = 0;
    P1_6 = 1;
    TL2 = greenOffSegmentReloadValue & 0xff;
    TH2 = greenOffSegmentReloadValue >> 8;
    RCAP2L = greenOnSegmentReloadValue & 0xff;
    RCAP2H = greenOnSegmentReloadValue >> 8;
    TF2 = 0;
    TR2 = 1;
  }
  ET2 = 1;
}

void configureLedOutputs(void) {
  pinMode(redLedPin, OUTPUT);
  pinMode(yellowLedPin, OUTPUT);
  pinMode(greenLedPin, OUTPUT);
  digitalWrite(redLedPin, HIGH); // high = off
  digitalWrite(yellowLedPin, HIGH);
  digitalWrite(greenLedPin, HIGH);

  // Hardware PWM for red and yellow. Inverted polarity (idle high, active low) suits LEDs that
  // light on low, so PWM_DATA is simply the brightness: 0 = off, 255 = full.
  PWM_DATA1 = 0;
  PWM_DATA2 = 0;
  PWM_CTRL |= bPWM1_POLAR | bPWM2_POLAR;
  PIN_FUNC |= bPWM1_PIN_X | bPWM2_PIN_X; // move PWM1 to P3.0 and PWM2 to P3.1
  PWM_CTRL |= bPWM1_OUT_EN | bPWM2_OUT_EN;

  // Timer2 for the green software PWM: 16-bit auto-reload, clocked at Fsys / 12
  T2CON = 0;
  T2MOD &= ~(bTMR_CLK | bT2_CLK);
}

// brightness * maximumBrightness / 255, rounded
uint8_t scaledBrightness(uint8_t brightness, uint8_t maximumBrightness) {
  return ((uint16_t)brightness * maximumBrightness + fullBrightness / 2) / fullBrightness;
}

void showColors(uint8_t colors, uint8_t brightness) {
  PWM_DATA1 = (colors & redColor) ? scaledBrightness(brightness, redMaximumBrightness) : 0;
  PWM_DATA2 = (colors & yellowColor) ? scaledBrightness(brightness, yellowMaximumBrightness) : 0;
  setGreenBrightness((colors & greenColor) ? scaledBrightness(brightness, greenMaximumBrightness) : 0);
}

void loadBrightnessSettings(void) {
  uint8_t flashHoldsSettings = eeprom_read_byte(settingsMarkerAddress) == settingsMarkerValue;
  if (flashHoldsSettings) {
    redMaximumBrightness = eeprom_read_byte(redMaximumBrightnessAddress);
    yellowMaximumBrightness = eeprom_read_byte(yellowMaximumBrightnessAddress);
    greenMaximumBrightness = eeprom_read_byte(greenMaximumBrightnessAddress);
  }
}

// Writes only the bytes that changed: the data flash wears out after about 10,000 writes.
void writeFlashByteIfChanged(uint8_t address, uint8_t value) {
  if (eeprom_read_byte(address) != value) {
    eeprom_write_byte(address, value);
  }
}

void saveBrightnessSettings(void) {
  writeFlashByteIfChanged(redMaximumBrightnessAddress, redMaximumBrightness);
  writeFlashByteIfChanged(yellowMaximumBrightnessAddress, yellowMaximumBrightness);
  writeFlashByteIfChanged(greenMaximumBrightnessAddress, greenMaximumBrightness);
  writeFlashByteIfChanged(settingsMarkerAddress, settingsMarkerValue);
}

// A slow "breath": brightness goes down and up again once per period, starting at full.
// The linear triangle is squared, because the eye sees brightness roughly that way, so the
// fade looks even instead of lingering at the bright end.
uint8_t breathingBrightness(uint32_t elapsedMilliseconds, uint16_t periodMilliseconds) {
  uint16_t halfPeriod = periodMilliseconds / 2;
  uint16_t positionInPeriod = (elapsedMilliseconds + halfPeriod) % periodMilliseconds;
  uint16_t distanceFromDarkest =
      (positionInPeriod < halfPeriod) ? positionInPeriod : periodMilliseconds - positionInPeriod;
  uint16_t linearBrightness = (uint32_t)distanceFromDarkest * fullBrightness / halfPeriod;
  return (linearBrightness * linearBrightness + fullBrightness) >> 8;
}

uint8_t brightnessForActiveMode(void) {
  uint32_t elapsedMilliseconds = millis() - modeStartMilliseconds;
  switch (activeMode) {
  case solidMode:
    return fullBrightness;
  case blinkMode: {
    uint8_t isInDarkHalf = (elapsedMilliseconds / blinkHalfPeriodMilliseconds) & 1;
    return isInDarkHalf ? 0 : fullBrightness;
  }
  case pulseMode:
    return breathingBrightness(elapsedMilliseconds, pulsePeriodMilliseconds);
  case slowPulseMode:
    return breathingBrightness(elapsedMilliseconds, slowPulsePeriodMilliseconds);
  default:
    return 0;
  }
}

void turnAllLedsOffAndStopPwm(void) {
  stopGreenPwm();
  PWM_CTRL &= ~(bPWM1_OUT_EN | bPWM2_OUT_EN);
  P3_0 = 1;
  P3_1 = 1;
  P1_6 = 1;
}

void jumpToBootloader(void) {
  delay(20); // give the "ok" answer time to leave
  turnAllLedsOffAndStopPwm();
  USB_CTRL = 0;
  EA = 0; // the bootloader expects all interrupts off
  TMOD = 0;
  delayMicroseconds(50000);
  delayMicroseconds(50000);
  __asm__("lcall #0x3800"); // the CH552's ROM bootloader
  while (1) {
  }
}

uint8_t stringsAreEqual(__xdata char *receivedText, char *expectedText) {
  while (*receivedText && *receivedText == *expectedText) {
    receivedText++;
    expectedText++;
  }
  return *receivedText == *expectedText;
}

void sendText(char *text) {
  USBSerial_print_s(text); // takes any char pointer; the USBSerial_print macro does not
}

void sendNumber(uint8_t number) {
  USBSerial_print_u(number);
}

void endReply(void) {
  USBSerial_write('\r');
  USBSerial_write('\n');
  USBSerial_flush();
}

void sendReply(char *replyText) {
  sendText(replyText);
  endReply();
}

// Reads a whole number 0-255 such as "128". Returns 0 (failure) for anything else.
uint8_t parseBrightness(__xdata char *text, uint8_t *parsedBrightness) {
  uint16_t value = 0;
  uint8_t digitCount = 0;
  while (*text) {
    uint8_t isDigit = (*text >= '0' && *text <= '9');
    if (!isDigit || digitCount == 3) {
      return 0;
    }
    value = value * 10 + (*text - '0');
    digitCount++;
    text++;
  }
  if (digitCount == 0 || value > fullBrightness) {
    return 0;
  }
  *parsedBrightness = value;
  return 1;
}

void sendBrightnessSettings(void) {
  sendText("bright ");
  sendNumber(redMaximumBrightness);
  sendText(" ");
  sendNumber(yellowMaximumBrightness);
  sendText(" ");
  sendNumber(greenMaximumBrightness);
  endReply();
}

// <bright> reports the settings, <bright, red, yellow, green> changes and saves them.
void handleBrightnessCommand(__xdata char **commandWords, uint8_t wordCount) {
  if (wordCount == 1) {
    sendBrightnessSettings();
    return;
  }
  uint8_t newRedMaximum = 0, newYellowMaximum = 0, newGreenMaximum = 0;
  uint8_t allNumbersAreValid = wordCount == 4 &&
                               parseBrightness(commandWords[1], &newRedMaximum) &&
                               parseBrightness(commandWords[2], &newYellowMaximum) &&
                               parseBrightness(commandWords[3], &newGreenMaximum);
  if (!allNumbersAreValid) {
    sendReply("err brightness: use <bright, red, yellow, green> with numbers 0-255");
    return;
  }
  redMaximumBrightness = newRedMaximum;
  yellowMaximumBrightness = newYellowMaximum;
  greenMaximumBrightness = newGreenMaximum;
  saveBrightnessSettings();

  // Show all three at their new maximum, so they can be compared side by side while tuning.
  activeMode = solidMode;
  activeColors = allColors;
  modeStartMilliseconds = millis();
  ledsNeedRedraw = 1; // the maximums changed, even if the mode was already "all, solid"
  sendReply("ok");
}

// Turns "red" / "yellow" / "green" / "all" into colour flags; noColors if unknown.
uint8_t colorsNamed(__xdata char *colorName) {
  if (stringsAreEqual(colorName, "red")) {
    return redColor;
  }
  if (stringsAreEqual(colorName, "yellow")) {
    return yellowColor;
  }
  if (stringsAreEqual(colorName, "green")) {
    return greenColor;
  }
  if (stringsAreEqual(colorName, "all")) {
    return allColors;
  }
  return noColors;
}

// Turns a mode name into a mode; 0xff if unknown. No mode name means solid.
#define unknownMode 0xff
uint8_t modeNamed(__xdata char *modeName) {
  if (modeName == 0 || stringsAreEqual(modeName, "") || stringsAreEqual(modeName, "solid") ||
      stringsAreEqual(modeName, "on")) {
    return solidMode;
  }
  if (stringsAreEqual(modeName, "off")) {
    return offMode;
  }
  if (stringsAreEqual(modeName, "blink")) {
    return blinkMode;
  }
  if (stringsAreEqual(modeName, "pulse")) {
    return pulseMode;
  }
  if (stringsAreEqual(modeName, "slowpulse")) {
    return slowPulseMode;
  }
  return unknownMode;
}

void handleCommand(void) {
  // Split the command at its commas, in place: each comma becomes the end of a word.
  __xdata char *commandWords[maximumCommandWords];
  uint8_t wordCount = 1;
  commandWords[0] = commandBuffer;
  for (uint8_t characterIndex = 0; characterIndex < commandLength; characterIndex++) {
    if (commandBuffer[characterIndex] == ',') {
      if (wordCount == maximumCommandWords) {
        sendReply("err too many words");
        return;
      }
      commandBuffer[characterIndex] = 0;
      commandWords[wordCount] = &commandBuffer[characterIndex + 1];
      wordCount++;
    }
  }
  __xdata char *firstWord = commandWords[0];
  __xdata char *modeName = (wordCount >= 2) ? commandWords[1] : 0;

  if (stringsAreEqual(firstWord, "boot")) {
    sendReply("ok");
    jumpToBootloader();
  }
  if (stringsAreEqual(firstWord, "id") || stringsAreEqual(firstWord, "?")) {
    sendReply("TrafficLight " firmwareVersion);
    return;
  }
  if (stringsAreEqual(firstWord, "bright")) {
    handleBrightnessCommand(commandWords, wordCount);
    return;
  }

  uint8_t newColors = colorsNamed(firstWord);
  if (newColors == noColors) {
    sendReply("err colour");
    return;
  }
  uint8_t newMode = modeNamed(modeName);
  if (newMode == unknownMode) {
    sendReply("err mode");
    return;
  }

  // Every command replaces the previous one, so all other LEDs go off.
  activeMode = newMode;
  activeColors = (newMode == offMode) ? noColors : newColors;
  modeStartMilliseconds = millis();
  sendReply("ok");
}

// Collects characters between '<' and '>' and handles each complete command.
void readSerialCommands(void) {
  while (USBSerial_available()) {
    char receivedCharacter = USBSerial_read();

    if (receivedCharacter == '<') {
      isReceivingCommand = 1;
      commandLength = 0;
    } else if (receivedCharacter == '>') {
      if (isReceivingCommand) {
        commandBuffer[commandLength] = 0;
        handleCommand();
      }
      isReceivingCommand = 0;
    } else if (isReceivingCommand) {
      uint8_t isWhitespace = (receivedCharacter == ' ' || receivedCharacter == '\t');
      if (isWhitespace) {
        continue;
      }
      uint8_t isUpperCase = (receivedCharacter >= 'A' && receivedCharacter <= 'Z');
      if (isUpperCase) {
        receivedCharacter += 'a' - 'A';
      }
      uint8_t bufferHasRoom = commandLength < commandBufferSize - 1; // keep room for the 0 at the end
      if (bufferHasRoom) {
        commandBuffer[commandLength] = receivedCharacter;
        commandLength++;
      } else {
        isReceivingCommand = 0; // too long: ignore this command
      }
    }
  }
}

void showPowerOnSequence(void) {
  showColors(redColor, fullBrightness);
  delay(250);
  showColors(yellowColor, fullBrightness);
  delay(250);
  showColors(greenColor, fullBrightness);
  delay(250);
  showColors(noColors, 0);
}

void setup() {
  USBInit();
  loadBrightnessSettings();
  configureLedOutputs();
  showPowerOnSequence();
}

void loop() {
  readSerialCommands();

  // Only touch the LEDs when something changed.
  uint8_t brightness = brightnessForActiveMode();
  uint8_t somethingChanged =
      ledsNeedRedraw || (brightness != shownBrightness) || (activeColors != shownColors);
  if (somethingChanged) {
    showColors(activeColors, brightness);
    shownBrightness = brightness;
    shownColors = activeColors;
    ledsNeedRedraw = 0;
  }
}

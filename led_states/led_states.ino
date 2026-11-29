#include <Arduino_RouterBridge.h>
#include <Arduino_LED_Matrix.h>
Arduino_LED_Matrix matrix;

// ---- States (the Linux side calls set_state(n) through the Bridge) ----
enum {
  IDLE      = 0,
  LISTENING = 1,
  THINKING  = 2,
  MARKING   = 3,
  SPEAKING  = 4,
  OFFLINE   = 5
};

volatile int currentState = IDLE;   // changed by set_state() from the Bridge thread

int set_state(int s)
{
  if (s < IDLE || s > OFFLINE) return -1;
  currentState = s;
  return s;
}

// ---- Frames ----
uint8_t eyesOpen[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,7,0,0,7,0,7,0,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

// Closed eyes sit on rows 4-5 everywhere (idle blink and offline).
uint8_t eyesClosed[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,7,7,7,7,0,7,7,7,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t mouthOpen[104] = {
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,7,0,0,7,0,7,0,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,7,7,7,7,0,0,0,0,
  0,0,0,0,0,7,7,7,0,0,0,0,0
};

uint8_t mouthClosed[104] = {
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,7,0,0,7,0,7,0,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,7,7,7,7,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t wave0[104] = {          // eyes only, looking right
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,7,7,0,0,0,7,7,0,0,0,0,0,
  7,0,0,7,0,7,0,0,7,0,0,0,0,
  7,0,7,7,0,7,0,7,7,0,0,0,0,
  7,0,7,7,0,7,0,7,7,0,0,0,0,
  0,7,7,0,0,0,7,7,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t wave1[104] = {          // small dim arc at the edge
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,7,7,0,0,0,7,7,0,0,0,0,0,
  7,0,0,7,0,7,0,0,7,0,0,0,3,
  7,0,7,7,0,7,0,7,7,0,0,3,0,
  7,0,7,7,0,7,0,7,7,0,0,0,3,
  0,7,7,0,0,0,7,7,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t wave2[104] = {          // medium arc, small one fading behind it
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,7,7,0,0,0,7,7,0,0,0,7,0,
  7,0,0,7,0,7,0,0,7,0,7,0,2,
  7,0,7,7,0,7,0,7,7,0,7,2,0,
  7,0,7,7,0,7,0,7,7,0,7,0,2,
  0,7,7,0,0,0,7,7,0,0,0,7,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t wave3[104] = {          // big arc reaches the eye, medium one behind
  0,0,0,0,0,0,0,0,0,0,0,7,0,
  0,7,7,0,0,0,7,7,0,0,7,3,0,
  7,0,0,7,0,7,0,0,7,7,3,0,0,
  7,0,7,7,0,7,0,7,7,7,3,0,0,
  7,0,7,7,0,7,0,7,7,7,3,0,0,
  0,7,7,0,0,0,7,7,0,0,7,3,0,
  0,0,0,0,0,0,0,0,0,0,0,7,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t wave4[104] = {          // big arc fading out
  0,0,0,0,0,0,0,0,0,0,0,3,0,
  0,7,7,0,0,0,7,7,0,0,3,0,0,
  7,0,0,7,0,7,0,0,7,3,0,0,0,
  7,0,7,7,0,7,0,7,7,3,0,0,0,
  7,0,7,7,0,7,0,7,7,3,0,0,0,
  0,7,7,0,0,0,7,7,0,0,3,0,0,
  0,0,0,0,0,0,0,0,0,0,0,3,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t think1[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,7,0,0,7,0,7,0,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,0,0,0,0,0,0,0,0
};

uint8_t think2[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,7,0,0,7,0,7,0,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,0,7,0,0,0,0,0,0
};

uint8_t think3[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,7,0,0,7,0,7,0,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,7,7,0,7,0,7,7,0,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,0,7,0,7,0,0,0,0
};

uint8_t blank[104] = { 0 };

uint8_t tick1[104] = {          // start of the short arm
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t tick2[104] = {          // short arm finished
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,0,0,0,0,0,0,0,0,
  0,0,0,0,0,7,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t tick3[104] = {          // long arm starts going up
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,7,0,0,0,7,0,0,0,0,0,
  0,0,0,0,7,0,7,0,0,0,0,0,0,
  0,0,0,0,0,7,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t tick4[104] = {          // long arm keeps going
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,7,0,0,0,
  0,0,0,0,0,0,0,0,7,0,0,0,0,
  0,0,0,7,0,0,0,7,0,0,0,0,0,
  0,0,0,0,7,0,7,0,0,0,0,0,0,
  0,0,0,0,0,7,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t tick5[104] = {          // full tick
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,7,0,0,
  0,0,0,0,0,0,0,0,0,7,0,0,0,
  0,0,0,0,0,0,0,0,7,0,0,0,0,
  0,0,0,7,0,0,0,7,0,0,0,0,0,
  0,0,0,0,7,0,7,0,0,0,0,0,0,
  0,0,0,0,0,7,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

// Offline: closed eyes on rows 4-5 (same as idle), Zzz floating up above them.
uint8_t sleepZ1[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,7,7,0,0,0,0,0,0,0,0,0,0,
  0,7,7,0,0,0,0,0,0,0,0,0,0,
  0,0,7,7,7,7,0,7,7,7,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t sleepZ2[104] = {
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,7,7,7,0,0,0,0,0,0,
  0,7,7,0,0,7,0,0,0,0,0,0,0,
  0,7,7,0,7,7,7,0,0,0,0,0,0,
  0,0,7,7,7,7,0,7,7,7,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

uint8_t sleepZ3[104] = {
  0,0,0,0,0,0,0,0,7,7,7,7,0,
  0,0,0,0,7,7,7,0,0,0,7,0,0,
  0,7,7,0,0,7,0,0,0,7,0,0,0,
  0,7,7,0,7,7,7,0,7,7,7,7,0,
  0,0,7,7,7,7,0,7,7,7,7,0,0,
  0,0,0,7,7,0,0,0,7,7,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0,
  0,0,0,0,0,0,0,0,0,0,0,0,0
};

// ---- Animation tables: frames + how long each one stays up (ms) ----
uint8_t* idleFrames[]           = { eyesOpen, eyesClosed };
const unsigned long idleMs[]    = { 2000, 400 };

uint8_t* listenFrames[]         = { wave0, wave1, wave2, wave3, wave4 };
const unsigned long listenMs[]  = { 500, 200, 200, 250, 200 };

uint8_t* thinkFrames[]          = { eyesOpen, think1, think2, think3 };
const unsigned long thinkMs[]   = { 400, 400, 400, 400 };

uint8_t* markFrames[]           = { blank, tick1, tick2, tick3, tick4, tick5 };
const unsigned long markMs[]    = { 300, 150, 150, 150, 150, 900 };   // hold the finished tick

uint8_t* sleepFrames[]          = { eyesClosed, sleepZ1, sleepZ2, sleepZ3 };
const unsigned long sleepMs[]   = { 800, 800, 800, 800 };

#define COUNT(a) (sizeof(a) / sizeof(a[0]))

// Draw frame number `step` of a state's animation and return how long to show it.
unsigned long showFrame(int state, int step)
{
  switch (state) {
    case LISTENING: step %= COUNT(listenFrames); matrix.draw(listenFrames[step]); return listenMs[step];
    case THINKING:  step %= COUNT(thinkFrames);  matrix.draw(thinkFrames[step]);  return thinkMs[step];
    case MARKING:   step %= COUNT(markFrames);   matrix.draw(markFrames[step]);   return markMs[step];
    case OFFLINE:   step %= COUNT(sleepFrames);  matrix.draw(sleepFrames[step]);  return sleepMs[step];
    case SPEAKING:  // mouth flaps at random speeds
      if (step % 2 == 0) { matrix.draw(mouthOpen);   return random(150, 500); }
      else               { matrix.draw(mouthClosed); return random(80, 300); }
    default:        step %= COUNT(idleFrames);   matrix.draw(idleFrames[step]);   return idleMs[step];
  }
}

// ---- Non-blocking animation player (millis, no delay) ----
int shownState = -1;
int step = 0;
unsigned long frameStart = 0;
unsigned long frameLength = 0;

void setup() {
  matrix.begin();
  matrix.setGrayscaleBits(3);
  Bridge.begin();
  Bridge.provide("set_state", set_state);
}

void loop() {
  int state = currentState;
  if (state != shownState) {       // new state: start its animation straight away
    shownState = state;
    step = 0;
    frameLength = 0;
  }
  if (millis() - frameStart >= frameLength) {
    frameStart = millis();
    frameLength = showFrame(state, step);
    step++;
  }
}

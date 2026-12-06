import React from 'react';
import { AbsoluteFill } from 'remotion';
import { TransitionSeries, linearTiming } from '@remotion/transitions';
import { fade } from '@remotion/transitions/fade';
import { slide } from '@remotion/transitions/slide';
import { BackgroundStage } from './components/BackgroundStage';
import { Soundtrack } from './components/Soundtrack';
import {
  SCENE_1_FRAMES,
  SCENE_2_FRAMES,
  SCENE_3_FRAMES,
  SCENE_4_FRAMES,
  SCENE_5_FRAMES,
  TRANSITION_FRAMES,
} from './config/timeline';
import { Scene1Intro } from './scenes/Scene1Intro';
import { Scene2Preparation } from './scenes/Scene2Preparation';
import { Scene3LiveRoom } from './scenes/Scene3LiveRoom';
import { Scene4ControlRoom } from './scenes/Scene4ControlRoom';
import { Scene5Closing } from './scenes/Scene5Closing';

export const HostraDemo: React.FC = () => {
  return (
    <AbsoluteFill>
      <BackgroundStage />
      <TransitionSeries>
        <TransitionSeries.Sequence name="Scene 1: Intro" durationInFrames={SCENE_1_FRAMES}>
          <Scene1Intro />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition
          presentation={fade()}
          timing={linearTiming({ durationInFrames: TRANSITION_FRAMES })}
        />
        <TransitionSeries.Sequence name="Scene 2: Preparation" durationInFrames={SCENE_2_FRAMES}>
          <Scene2Preparation />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition
          presentation={slide({ direction: 'from-right' })}
          timing={linearTiming({ durationInFrames: TRANSITION_FRAMES })}
        />
        <TransitionSeries.Sequence name="Scene 3: Live Room" durationInFrames={SCENE_3_FRAMES}>
          <Scene3LiveRoom />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition
          presentation={fade()}
          timing={linearTiming({ durationInFrames: TRANSITION_FRAMES })}
        />
        <TransitionSeries.Sequence name="Scene 4: Control Room" durationInFrames={SCENE_4_FRAMES}>
          <Scene4ControlRoom />
        </TransitionSeries.Sequence>
        <TransitionSeries.Transition
          presentation={fade()}
          timing={linearTiming({ durationInFrames: TRANSITION_FRAMES })}
        />
        <TransitionSeries.Sequence name="Scene 5: Closing" durationInFrames={SCENE_5_FRAMES}>
          <Scene5Closing />
        </TransitionSeries.Sequence>
      </TransitionSeries>
      <Soundtrack />
    </AbsoluteFill>
  );
};

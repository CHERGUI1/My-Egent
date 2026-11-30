import React from 'react';
import {Arches, Badge, Card, Figure, Gate, HillsBack, HillsFront, Key, Medallion, Mosque, Pillar, Rings, Scene, Town, useT, clamp} from './parts';
import {interpolate} from 'remotion';
import {amiri, C, arabic} from './theme';

// Lower zone: starts at top: 850px; hills run to the bottom of the frame.
export const Stage: React.FC = () => {
  const {t} = useT();
  const boost = interpolate(t, [62, 63.5], [0.3, 1], clamp);
  return (
    <div style={{position: 'absolute', top: 850, left: 0, width: 1080, height: 1070, overflow: 'hidden'}}>
      <HillsBack />

      {/* 1. hook */}
      <Scene from={0} to={5.6}>
        <Gate />
        <Key x={540} y={520} />
        <Badge text="مفتاح الدخول إلى الإسلام" x={540} y={90} w={700} at={0.6} />
      </Scene>

      {/* 2. the two testimonies */}
      <Scene from={5.5} to={12.6}>
        <Pillar x={290} />
        <Pillar x={790} />
        <Badge text="شهادة أن لا إله إلا الله" x={790} y={100} w={440} at={7.26} size={36} />
        <Badge text="شهادة أن محمداً رسول الله" x={290} y={100} w={440} at={9.95} size={36} />
      </Scene>

      {/* 3. first testimony */}
      <Scene from={12.5} to={25.5}>
        <Figure x={540} />
        <Badge text="إفراد الله بالعبادة" x={790} y={90} w={380} at={15.9} size={36} />
        <Badge text="لا ندعو إلا إياه" x={290} y={200} w={380} at={19.46} size={36} />
        <Badge text="لا نتوكل إلا عليه" x={800} y={310} w={380} at={21.35} size={36} />
      </Scene>

      {/* 4. second testimony */}
      <Scene from={25.4} to={38.3}>
        <Town />
        <Medallion label="محمد ﷺ" x={540} y={250} size={270} at={25.7} />
        <Badge text="الإيمان برسالته" x={830} y={110} w={340} at={29.37} size={34} />
        <Badge text="تصديقه فيما أخبر" x={250} y={110} w={340} at={31.71} size={34} />
        <Badge text="طاعته فيما أمر" x={830} y={290} w={340} at={33.69} size={34} />
        <Badge text="اجتناب ما نهى عنه" x={250} y={290} w={340} at={35.62} size={34} />
      </Scene>

      {/* 5. condition of action */}
      <Scene from={38.2} to={49.1}>
        <Rings t0={42.6} t1={45.0} />
        <Medallion label="الإيمان" x={540} y={330} size={150} at={45.0} />
        <Badge text="قول باللسان + إيمان بالقلب + عمل بالجوارح" x={540} y={110} w={940} at={44.2} size={38} strong />
      </Scene>

      {/* 6. Qur'anic proof */}
      <Scene from={49.0} to={55.0}>
        <Card x={540} y={120} w={900} at={49.4}>
          <div style={{fontFamily: amiri, fontWeight: 700, fontSize: 68, lineHeight: 1.9, color: C.ink, ...arabic}}>
            ﴿فَاعْلَمْ أَنَّهُ لَا إِلَٰهَ إِلَّا اللَّهُ﴾
          </div>
          <div style={{height: 2, margin: '16px 140px', background: `linear-gradient(90deg, transparent, ${C.gold}, transparent)`}} />
          <div style={{fontFamily: amiri, fontSize: 36, color: C.brown, ...arabic}}>سورة محمد - آية 19</div>
        </Card>
      </Scene>

      {/* 7. hadith proof */}
      <Scene from={54.9} to={62.3}>
        <Arches />
        <Card x={540} y={100} w={900} at={58.0} tag="رواه البخاري">
          <div style={{fontFamily: amiri, fontWeight: 700, fontSize: 56, lineHeight: 1.7, color: C.ink, ...arabic}}>«من قال لا إله إلا الله دخل الجنة»</div>
        </Card>
      </Scene>

      {/* 8. outro */}
      <Scene from={62.2} to={72}>
        <Mosque x={540} scale={1.1} />
        <Badge text="التوحيد واتباع السنة = استقامة الحياة" x={540} y={110} w={940} at={64.8} size={40} strong />
      </Scene>

      <HillsFront boost={boost} />
    </div>
  );
};

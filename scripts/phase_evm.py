import os, subprocess, time
import numpy as np
from scipy import fft, signal, ndimage
N = 512       # Frame dimensions
T = 746       # Number of frames
FPS = 30      # Frame rate
ALPHA = 5.0  # Phase amplification gain
src=r"Z:\261119_111kHz\261012_AUZ_74kHz_1\261012_AUZ_74kHz_1_HD\avi\moment0ff.avi"
out=r'moment0ff_phase_EVM.mp4'
# Analytic multiscale oriented frequency windows, with a square-partition
# raised-cosine radial bank and four steerable cosine-power orientations.
frames=np.memmap('frames.dat',mode='w+',dtype=np.uint8,shape=(T,N,N))
p=subprocess.Popen(['ffmpeg','-v','error','-i',src,'-f','rawvideo','-pix_fmt','gray','-'],stdout=subprocess.PIPE)
for i in range(T):
    data=p.stdout.read(N*N)
    if len(data)!=N*N: raise RuntimeError(f'frame {i} unavailable')
    frames[i]=np.frombuffer(data,dtype=np.uint8).reshape(N,N)
assert p.wait()==0
F=np.memmap('fourier.dat',mode='w+',dtype=np.complex64,shape=(T,N,N))
D=np.memmap('delta.dat',mode='w+',dtype=np.complex64,shape=(T,N,N)); D[:]=0
for i in range(0,T,8):
    F[i:i+8]=fft.fftshift(fft.fft2(frames[i:i+8].astype(np.float32),axes=(-2,-1),workers=4),axes=(-2,-1))
F.flush()
sos=signal.butter(2,[.5,3.],btype='bandpass',fs=FPS,output='sos').astype(np.float32)
for center in [80,40,20,10,5]:
    n=4*center+8
    if n%2: n+=1
    z=N//2-n//2; sl=slice(z,z+n)
    q=np.arange(-n//2,n//2,dtype=np.float32)
    xx,yy=np.meshgrid(q,q)
    rad=np.hypot(xx,yy); theta=np.arctan2(yy,xx)
    l=np.log2(np.maximum(rad,1e-6)/center)
    radial=np.where(np.abs(l)<1,np.cos(np.pi/2*l),0).astype(np.float32)
    angles=np.arange(4)*np.pi/4
    norm=np.sqrt(sum(np.cos(theta-a)**6 for a in angles)).astype(np.float32)
    for oi,a in enumerate(angles):
        start=time.monotonic()
        mask=(radial*(np.maximum(np.cos(theta-a),0)**3)/norm).astype(np.float32)
        C=np.empty((T,n,n),np.complex64)
        for i in range(0,T,12):
            C[i:i+12]=fft.ifft2(fft.ifftshift(F[i:i+12,sl,sl]*mask,axes=(-2,-1)),axes=(-2,-1),workers=4)
        # Relative phase to average complex reference, with temporal
        # unwrapping.  Zero-phase Butterworth filter along the time axis.
        ref=C.mean(axis=0)
        ref=np.exp(-1j*np.angle(ref)).astype(np.complex64)
        P=np.empty((T,n,n),np.float32)
        for row in range(0,n,8):
            c=C[:,row:row+8,:]
            ph=np.angle(c*ref[row:row+8]).transpose(1,2,0).copy()
            ph=np.unwrap(ph,axis=-1)
            filt=signal.sosfiltfilt(sos,ph,axis=-1,padlen=75)
            P[:,row:row+8,:]=filt.transpose(2,0,1)
        # Amplitude-weighted spatial smoothing and bounded phase shift.
        # Magnify the phase, retaining the original coefficient magnitude.
        for i in range(0,T,12):
            c=C[i:i+12]
            amp=np.abs(c)
            w=amp**2
            den=ndimage.gaussian_filter(w,(0,1.3,1.3),mode='reflect')
            num=ndimage.gaussian_filter(P[i:i+12]*w,(0,1.3,1.3),mode='reflect')
            phase=num/(den+1e-8)
            # Smooth soft limit keeps amplified phase within local filter support.
            change=.85*np.tanh(ALPHA*phase/.85)
            corrected=c*(np.exp(1j*change)-1)
            delta=fft.fftshift(fft.fft2(corrected,axes=(-2,-1),workers=4),axes=(-2,-1))*mask
            D[i:i+12,sl,sl]+=delta
        print(f'scale={center} orientation={oi+1}/4 elapsed={time.monotonic()-start:.1f}s',flush=True)
        del C,P
    D.flush()
# Reconstruct by adding conjugate-symmetric phase-change bands to source.
enc=subprocess.Popen(['ffmpeg','-v','error','-y','-f','rawvideo','-pix_fmt','gray','-s','512x512','-r','30','-i','-','-c:v','libx264','-preset','fast','-crf','15','-pix_fmt','yuv420p','-movflags','+faststart',out],stdin=subprocess.PIPE)
diffmean=[]; clipfrac=[]
for i in range(0,T,8):
    d=2*fft.ifft2(fft.ifftshift(D[i:i+8],axes=(-2,-1)),axes=(-2,-1),workers=4).real
    result=frames[i:i+8].astype(np.float32)+d
    diffmean.append(float(np.abs(d).mean()))
    clipfrac.append(float(((result<0)|(result>255)).mean()))
    enc.stdin.write(np.rint(result).clip(0,255).astype(np.uint8).tobytes())
enc.stdin.close(); assert enc.wait()==0
print('Mean absolute pixel change:',np.mean(diffmean),'Clipping fraction:',np.mean(clipfrac),flush=True)
